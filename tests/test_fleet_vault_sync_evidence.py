"""What a sync has once read of the event chain stays on record: the evidence protocol.

Black box: every command runs in a process of its own and is judged by its exit status,
its output and the files it leaves. Faults sit in the calls to the operating system, not
in the publisher. Two processes that race are two processes, held at a barrier of files.
"""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from tests.fleet_vault_sync_fixtures import (
    CANDIDATE,
    ROOT,
    SOURCES,
    SyncHost,
    append_access,
    hashes,
    write_memories,
)

PUBLISHER = ROOT / "scripts" / "fleet_vault_publish.py"
DOCUMENT = ROOT / "docs" / "fleet-vault-sync.md"
CHAIN = ("events.jsonl", "events.state.json")
CHECKPOINT, START, PUBLISHED = "checkpoint.json", "sync-start.json", "published.json"

needs_permissions = pytest.mark.skipif(os.geteuid() == 0, reason="root writes everywhere")


def receipt(chain: list[str]) -> str:
    """What ``start`` and ``publish`` print about ``chain``. The digest is part of the format."""

    return json.dumps(
        {
            "event_count": len(chain),
            "last_hash": chain[-1] if chain else "0" * 64,
            "digest": hashlib.sha256("\n".join(chain).encode()).hexdigest(),
        }
    )


# -- faults and races ----------------------------------------------------------

#: Runs the publisher after changing how calls to the operating system behave.
_FAULTY = """
import io, os, runpy, sys, time
from pathlib import Path
def intercept(module, name, before):
    real = getattr(module, name)
    def call(*args, **kwargs):
        before(" ".join(str(a) for a in args))
        return real(*args, **kwargs)
    setattr(module, name, call)
{fault}
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def fails(call: str, target: str, code: int = errno.ENOSPC) -> str:
    """``call``, for example ``os.replace``, fails on paths that contain ``target``."""

    module, _, name = call.partition(".")
    return f"""
def refuse(paths):
    if {target!r} in paths:
        raise OSError({code}, os.strerror({code}))
intercept({module}, {name!r}, refuse)
"""


def stops(barrier: Path, call: str, target: str) -> str:
    """The first ``call`` on a path that contains ``target`` waits for ``<barrier>.go``."""

    module, _, name = call.partition(".")
    return f"""
def wait(paths, barrier=Path({str(barrier)!r})):
    if {target!r} in paths and not barrier.exists():
        barrier.touch()
        while not Path(f"{{barrier}}.go").exists():
            time.sleep(0.01)
intercept({module}, {name!r}, wait)
"""


@contextlib.contextmanager
def held(lock: Path) -> Iterator[None]:
    """Another process has ``lock``."""

    code = (
        "import sys; from filelock import FileLock; lock = FileLock(sys.argv[1]);"
        "lock.acquire(timeout=20); print('held', flush=True); sys.stdin.read()"
    )
    with subprocess.Popen(
        [sys.executable, "-c", code, str(lock)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        assert process.stdout is not None
        assert process.stdout.readline() == "held\n"
        yield


class Stopped:
    """A command that waits at a barrier; ``code`` and ``output`` are there once it went on."""

    code: int
    output: str


class Site:
    """A vault, its state directory, and a person who can put files back."""

    def __init__(self, base: Path) -> None:
        self.base = base
        self.root, self.state = base / "fleet-vault", base / "state"
        self.staged, self.next = base / "staged", base / "fleet-vault.next"

    # the chain, as memfw and ``cp`` see it

    def append(self, count: int) -> None:
        append_access(self.root, count)

    def hashes(self) -> list[str]:
        return hashes(self.root)

    def events(self) -> dict[str, bytes]:
        return {name: (self.root / name).read_bytes() for name in CHAIN}

    def put(self, events: dict[str, bytes]) -> None:
        for name, data in events.items():
            (self.root / name).write_bytes(data)

    def fork(self, common: dict[str, bytes], count: int) -> None:
        """Replace everything after ``common`` with ``count`` other events."""

        self.put(common)
        self.append(count)

    # the publisher

    def _command(self, name: str, options: tuple[str, ...], fault: str) -> list[str]:
        places = [str(self.root), str(self.state)]
        if name == "publish":
            shutil.rmtree(self.next, ignore_errors=True)
            shutil.copytree(self.staged, self.next)
            places.insert(1, str(self.next))
        start = [str(PUBLISHER)]
        if fault:
            start = ["-c", _FAULTY.format(fault=fault), *start]
        return [sys.executable, *start, name, *places, *options]

    @staticmethod
    def _environment() -> dict[str, str]:
        kept = {key: value for key, value in os.environ.items() if "FLEET_SYNC" not in key}
        sources = os.pathsep.join(map(str, SOURCES))
        return {**kept, "PYTHONPATH": sources, "PYTHONDONTWRITEBYTECODE": "1"}

    def run(self, name: str, *options: str, fault: str = "") -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            self._command(name, options, fault),
            env=self._environment(),
            capture_output=True,
            text=True,
            timeout=120,
        )

    def code(self, name: str, *options: str, fault: str = "") -> int:
        return self.run(name, *options, fault=fault).returncode

    def ok(self, name: str, *options: str) -> str:
        result = self.run(name, *options)
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    @contextlib.contextmanager
    def stopped(
        self, name: str, *options: str, at: tuple[str, str], fault: str = ""
    ) -> Iterator[Stopped]:
        """The command stops at the system call ``at`` and goes on when the block ends."""

        barrier = self.base / f"barrier-{time.monotonic_ns()}"
        process = subprocess.Popen(
            self._command(name, options, fault + stops(barrier, *at)),
            env=self._environment(),
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        outcome = Stopped()
        try:
            until = time.monotonic() + 60
            while not barrier.exists():
                assert process.poll() is None, process.communicate()[0]
                assert time.monotonic() < until, "it never reached the barrier"
                time.sleep(0.01)
            yield outcome
            Path(f"{barrier}.go").touch()
            outcome.output = process.communicate(timeout=60)[0]
            outcome.code = process.returncode
        finally:
            process.kill()
            process.wait()

    def sync(self) -> None:
        started = self.ok("start")
        published = self.ok("publish", "--started", started)
        self.ok("finish", "--started", started, "--published", published)

    # the state directory

    def view(self, name: str) -> Path:
        return self.state / name

    def count(self, view: str) -> int:
        return int(json.loads(self.view(view).read_text(encoding="utf-8"))["event_count"])

    def records(self, directory: str = "observations") -> dict[str, dict[str, Any]]:
        return {
            path.stem: json.loads(path.read_text(encoding="utf-8"))
            for path in sorted((self.state / directory).glob("*.json"))
        }

    def chains(self, directory: str = "observations") -> list[list[str]]:
        return [record["chain_hashes"] for record in self.records(directory).values()]

    def id_of(self, chain: list[str]) -> str:
        found = [name for name, record in self.records().items() if record["chain_hashes"] == chain]
        assert found, self.records().keys()
        return found[0]

    def evidence(self) -> dict[str, bytes]:
        """Every immutable file by name, wherever it is."""

        return {
            path.name: path.read_bytes()
            for directory in ("observations", "archive", "resolutions", "legacy")
            for path in (self.state / directory).glob("*")
        }

    def assert_nothing_lost_since(self, before: dict[str, bytes]) -> None:
        now = self.evidence()
        assert {name: now.get(name) for name in before} == before


@pytest.fixture(scope="module")
def template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """One complete sync over a chain of 5 events."""

    base = tmp_path_factory.mktemp("evidence")
    site = Site(base)
    site.staged.mkdir()
    write_memories(site.staged / "memories", {"m0": "aardvark", "m1": "gazelle"})
    (site.staged / "concepts").mkdir()
    (site.staged / "concepts" / "alpha.md").write_text("# alpha\n", encoding="utf-8")
    (site.staged / "vault.yaml").write_text("schema_version: 1\n", encoding="utf-8")
    MemoryIndex(site.staged / "index.sqlite3").rebuild(Repository(site.staged))
    site.ok("publish")
    site.append(5)
    site.sync()
    return base


@pytest.fixture
def site(template: Path, tmp_path: Path) -> Site:
    shutil.copytree(template, tmp_path / "site", symlinks=True)
    return Site(tmp_path / "site")


# -- an observation ------------------------------------------------------------


def test_each_command_puts_the_whole_chain_it_checked_on_record(site: Site) -> None:
    """Not a count and a digest: with these alone a lost chain cannot be told from another."""

    site.append(2)
    seven, started = site.hashes(), site.ok("start")
    assert seven in site.chains()  # before ``start`` has told anybody
    site.append(1)
    eight, published = site.hashes(), site.ok("publish", "--started", started)
    assert eight in site.chains()
    site.append(1)
    site.ok("finish", "--started", started, "--published", published)

    records = {**site.records("archive"), **site.records()}
    seen = {
        kind: (record["chain_hashes"], record["origin"]["command"])
        for record in records.values()
        for kind in [record["kind"]]
    }
    assert seen["start"] == (seven, "start")
    assert seen["publish-observed"] == (eight, "publish")
    assert seen["finish-observed"] == (site.hashes(), "finish")
    for name, record in records.items():
        assert record["protocol"] == 2
        assert record["checkpoint"] == json.loads(receipt(record["chain_hashes"]))
        assert re.match(r"\d{8}T\d{12}Z-", name) and record["run_id"] in name
        assert record["observed_at"].endswith("Z")
    last = [record["run_id"] for name, record in sorted(records.items())][-3:]
    assert len(set(last)) == 1  # start, publish and finish of one sync


def test_a_chain_that_only_grew_converges(site: Site) -> None:
    """The 7 events are a proven prefix of the 10, so the record of the 10 may take over."""

    site.append(2)
    site.sync()
    before, seven = site.evidence(), site.hashes()
    site.append(3)
    site.sync()
    assert site.chains() == [site.hashes()]
    assert seven in site.chains("archive")
    site.assert_nothing_lost_since(before)
    assert site.count(CHECKPOINT) == 10
    assert not site.view(START).exists() and not site.view(PUBLISHED).exists()

    files = site.evidence()
    site.sync()  # nothing new was read, so there is nothing to add
    assert site.evidence() == files


def test_syncs_that_fail_for_days_leave_one_record_to_check(site: Site) -> None:
    """Every start reads what is in ``observations``. What is proven covered moves out."""

    for _ in range(4):
        site.append(1)
        site.ok("start")
    assert len(site.records()) == 2  # the last proven one and the one of this run
    assert len(site.hashes()) == 9 and site.hashes() in site.chains()


# -- the chain of an earlier run is gone ---------------------------------------


@pytest.mark.parametrize("count", [2, 3], ids=["equal-length", "longer"])
def test_a_fork_is_not_accepted_for_its_length(site: Site, count: int) -> None:
    """START and the chain are replaced during the pull. 7 or 8 events, but not the same 7."""

    five = site.events()
    site.append(2)
    seven, chain = site.events(), site.hashes()
    started = site.ok("start")
    site.fork(five, count)
    fork = site.hashes()
    site.view(START).write_text(receipt(fork), encoding="utf-8")

    assert site.code("publish", "--started", started) == 10
    for _ in range(2):  # refusing once must not use the evidence up
        assert site.code("start") == 10
    assert chain in site.chains() and fork in site.chains()  # for the person who decides

    anchor = site.base / "seven.json"
    anchor.write_text(started, encoding="utf-8")
    verify = [sys.executable, str(PUBLISHER), "verify", str(site.root), "--against", str(anchor)]
    assert subprocess.run(verify, env=site._environment(), capture_output=True).returncode == 10
    site.put(seven)
    assert subprocess.run(verify, env=site._environment(), capture_output=True).returncode == 0
    assert json.loads(site.ok("start"))["digest"] == json.loads(receipt(chain))["digest"]


def test_a_fork_that_goes_on_is_recorded_once(site: Site) -> None:
    """The chain on disk is recorded for ``resolve``. One record names the fork."""

    five = site.events()
    site.append(2)
    site.ok("start")
    site.fork(five, 2)
    for _ in range(3):
        assert site.code("start") == 10
        site.append(1)
    assert len(site.records()) == 3  # 5 events of the last sync, 7 of the run, and the fork


@pytest.mark.parametrize("view", [CHECKPOINT, START, PUBLISHED])
def test_a_lost_view_is_not_lost_evidence(site: Site, view: str) -> None:
    """All three files are gone or weaker than the chain that was read. They only show it."""

    five = site.events()
    site.append(2)
    seven, started = site.events(), site.ok("start")
    site.ok("publish", "--started", started)
    for name in (CHECKPOINT, START, PUBLISHED):
        site.view(name).unlink(missing_ok=True)
    site.view(view).write_text(receipt(site.hashes()[:5]), encoding="utf-8")
    site.put(five)
    for _ in range(2):
        assert site.code("start") == 10
    site.put(seven)
    site.ok("start")
    assert site.count(CHECKPOINT) == 7  # made again from the observations


# -- what the last check has read ----------------------------------------------


def test_checkpoint_that_cannot_be_written_costs_no_evidence(site: Site) -> None:
    """The publish kept 7 events, the last check read 10, and only checkpoint.json fails."""

    site.append(2)
    started = site.ok("start")
    published = site.ok("publish", "--started", started)
    seven = site.events()
    site.append(3)
    ten, chain = site.events(), site.hashes()
    command = ("finish", "--started", started, "--published", published)
    result = site.run(*command, fault=fails("os.replace", CHECKPOINT, errno.EISDIR))
    assert (result.returncode, result.stdout) == (13, "")
    assert site.count(CHECKPOINT) == 7
    site.put(seven)
    for _ in range(2):
        assert site.code("start") == 10
    assert chain in site.chains()

    site.put(ten)
    site.ok("start")
    assert site.count(CHECKPOINT) == 10  # brought up to date from the observation
    site.sync()


@pytest.mark.parametrize(("call", "target"), [("os.replace", CHECKPOINT), ("os.link", "/archive/")])
def test_start_records_the_chain_before_it_catches_up_on_an_earlier_run(
    site: Site, call: str, target: str
) -> None:
    """checkpoint.json and archive/ may stay behind for days. What each run reads must not."""

    site.append(2)
    started = site.ok("start")
    published = site.ok("publish", "--started", started)
    site.append(1)
    command = ("finish", "--started", started, "--published", published)
    assert site.code(*command, fault=fails("os.replace", CHECKPOINT)) == 13
    eight = site.events()
    for _ in range(2):
        site.append(1)
        assert site.code("start", fault=fails(call, target)) == 13
        assert site.hashes() in site.chains()
    ten = site.events()
    site.put(eight)
    for _ in range(2):
        assert site.code("start") == 10
    site.put(ten)
    site.sync()
    assert site.count(CHECKPOINT) == 10


@pytest.mark.parametrize(("command", "code"), [("start", 13), ("recover", 13), ("publish", 11)])
def test_an_earlier_publish_is_closed_after_the_chain_is_on_record(
    site: Site, command: str, code: int
) -> None:
    """Its journal stays open while checkpoint.json cannot be written, and the chain grows."""

    site.append(2)
    started, broken = site.ok("start"), fails("os.replace", CHECKPOINT)
    assert site.code("publish", "--started", started, fault=broken) == 13
    assert site.view("journal.json").exists()
    seven = site.events()
    site.append(2)
    options = ("--started", started) if command == "publish" else ()
    assert site.code(command, *options, fault=broken) == code
    assert site.hashes() in site.chains()
    nine = site.events()
    site.put(seven)
    for _ in range(2):
        assert site.code("start") == 10
    site.put(nine)
    site.sync()


@pytest.mark.parametrize("command", ["start", "recover", "publish"])
def test_a_migration_that_cannot_move_a_view_records_what_each_run_reads(
    site: Site, command: str
) -> None:
    """The first run after the upgrade can fail for days, too, while the chain grows."""

    for name in ("observations", "archive", "resolutions", "legacy"):
        shutil.rmtree(site.state / name, ignore_errors=True)
    site.view("protocol").unlink()
    assert site.count(CHECKPOINT) == 5
    kept = []
    for _ in range(2):
        site.append(1)
        kept.append(site.events())
        assert site.code(command, fault=fails("os.rename", CHECKPOINT)) == 11
        assert not site.view("protocol").exists()
        assert site.hashes() in site.chains()
    site.put(kept[0])
    for _ in range(2):
        assert site.code("start") == 10
    site.put(kept[1])
    site.sync()
    assert site.count(CHECKPOINT) == 7


def test_what_a_kill_left_of_a_file_is_in_nobodys_way(site: Site) -> None:
    """Temporary names are random, so a leftover neither blocks a write nor counts as evidence."""

    site.view(f"{CHECKPOINT}.tmp").mkdir()  # the one fixed name of the version before
    (site.state / "observations" / ".half.json.0.tmp").write_text("{", encoding="utf-8")
    (site.state / "observations" / ".half.json").write_text("{", encoding="utf-8")
    site.append(2)
    site.sync()
    assert site.count(CHECKPOINT) == 7


@needs_permissions
@pytest.mark.parametrize(("command", "code"), [("start", 11), ("publish", 11), ("finish", 13)])
def test_an_observation_that_cannot_be_saved_is_not_passed_over(
    site: Site, command: str, code: int
) -> None:
    """Nothing may claim that these events are protected, and a person has to learn it."""

    options: list[str] = []
    if command != "start":
        options = ["--started", site.ok("start")]
    if command == "finish":
        options += ["--published", site.ok("publish", *options)]
    site.append(3)
    chain, checkpoint = site.hashes(), site.view(CHECKPOINT).read_bytes()
    memories = (site.root / "memories").stat().st_ino
    observations = site.state / "observations"
    observations.chmod(0o500)
    try:
        result = site.run(command, *options)
    finally:
        observations.chmod(0o700)

    assert (result.returncode, result.stdout) == (code, "")
    assert "UNSAVED EVIDENCE" in result.stderr
    for part in (*json.loads(receipt(chain)).values(), *chain[5:]):
        assert str(part) in result.stderr
    assert re.search(r"(?i)stop the sync", result.stderr) and "copy" in result.stderr
    assert chain not in site.chains()
    assert site.view(CHECKPOINT).read_bytes() == checkpoint
    assert (site.root / "memories").stat().st_ino == memories
    assert not site.view("journal.json").exists()
    site.sync()  # it was only the disk


# -- two processes -------------------------------------------------------------


@pytest.mark.parametrize(
    "at",
    [("os.fsync", ""), ("os.replace", CHECKPOINT), ("os.unlink", START)],
    ids=["first-fsync", "checkpoint", "cleanup"],
)
def test_record_of_a_run_that_timed_out_survives_the_lock_holder(
    site: Site, at: tuple[str, str]
) -> None:
    """The holder knows 5 events. It must not remove what it has never looked at."""

    five, weak = site.events(), receipt(site.hashes())
    site.append(2)
    seven, chain = site.events(), site.hashes()
    strong = receipt(chain)
    site.put(five)
    site.view(START).write_text(weak, encoding="utf-8")
    with site.stopped("finish", "--started", weak, "--published", weak, at=at) as holder:
        late = site.run("finish", "--started", strong, "--published", strong, "--timeout", "0.15")
        assert late.returncode == 12, late.stderr
    for _ in range(2):
        assert site.code("start") == 10
    assert json.loads(strong) in [record["checkpoint"] for record in site.records().values()]
    assert holder.code == (0 if at[1] == START else 10), holder.output  # met it, or was past it
    site.put(seven)
    site.ok("start")


def test_two_runs_that_time_out_keep_both_records(site: Site) -> None:
    """The one that knows less has looked before the other writes, and writes after it."""

    five, weak = site.events(), receipt(site.hashes())
    site.append(2)
    seven, strong = site.events(), receipt(site.hashes())
    site.put(five)

    def options(published: str) -> tuple[str, ...]:
        return ("--started", "null", "--published", published, "--timeout", "0.2")

    with held(site.root / ".memfw.lock"):
        at = ("os.replace", PUBLISHED)
        with site.stopped("finish", *options(weak), at=at) as first:
            assert site.code("finish", *options(strong)) == 12
        assert first.code == 12, first.output
    for _ in range(2):
        assert site.code("start") == 10
    site.put(seven)
    site.ok("start")


@needs_permissions
@pytest.mark.parametrize(("command", "code"), [("publish", 11), ("finish", 13)])
def test_a_state_lock_that_cannot_be_opened_costs_no_receipt(
    site: Site, command: str, code: int
) -> None:
    """The chain and the state were put back during the sync, and not by the same user."""

    five, saved = site.events(), site.base / "saved"
    shutil.copytree(site.state, saved)
    site.append(2)
    options = ["--started", site.ok("start")]
    if command == "finish":
        options += ["--published", site.ok("publish", *options)]
    seven = site.events()
    site.put(five)
    shutil.rmtree(site.state)
    saved.rename(site.state)
    lock = site.state / "lock"
    lock.chmod(0)
    result = site.run(command, *options)
    lock.chmod(0o600)
    assert (result.returncode, result.stdout) == (code, "")
    for _ in range(2):
        assert site.code("start") == 10
    site.put(seven)
    site.ok("start")


@pytest.mark.parametrize("call", ["os.link", "os.replace"])
def test_records_made_at_the_same_moment_do_not_share_a_file(site: Site, call: str) -> None:
    """The first has written its record, but not named it yet, when the second writes one."""

    five = site.events()
    site.append(2)
    seven, strong = site.events(), receipt(site.hashes())
    site.fork(five, 1)
    six, other = site.events(), receipt(site.hashes())

    def options(published: str) -> tuple[str, ...]:
        return ("--started", "null", "--published", published, "--timeout", "0.2")

    with held(site.root / ".memfw.lock"):
        with site.stopped("finish", *options(strong), at=(call, str(site.state))) as first:
            assert site.code("finish", *options(other)) == 12
        assert first.code == 12, first.output
    for chain in (six, seven):  # neither chain has what the other process saw
        site.put(chain)
        assert site.code("start") == 10
    on_record = [record["checkpoint"] for record in site.records().values()]
    assert json.loads(strong) in on_record and json.loads(other) in on_record


def test_a_record_that_arrives_during_the_last_check_is_not_retired(site: Site) -> None:
    """It was not among those that were checked, so it stays, although it would pass."""

    site.append(2)
    started = site.ok("start")
    published = site.ok("publish", "--started", started)
    early = receipt(site.hashes()[:6])  # nobody has this on record as such
    command = ("finish", "--started", started, "--published", published)
    with site.stopped(*command, at=("os.replace", CHECKPOINT)) as holder:
        late = ("--started", early, "--published", early, "--timeout", "0.1")
        assert site.code("finish", *late) == 12
    assert holder.code == 0, holder.output
    on_record = [record["checkpoint"]["event_count"] for record in site.records().values()]
    assert sorted(on_record) == [6, 7]
    site.sync()
    assert site.chains() == [site.hashes()]  # the next sync has checked it


COMMANDS = ("start", "recover", "publish", "finish", "resolve")


def _options(site: Site, command: str) -> list[str]:
    now = receipt(site.hashes())
    reason = site.base / "reason.txt"
    reason.write_text("a test\n", encoding="utf-8")
    return {
        "publish": ["--started", now],
        "finish": ["--started", now, "--published", now],
        "resolve": ["--keep-observation", next(iter(site.records()), "none")]
        + ["--reason-file", str(reason)],
    }.get(command, [])


@pytest.mark.parametrize("lock", ["state", "vault"])
@pytest.mark.parametrize("command", COMMANDS)
def test_no_command_touches_the_state_without_both_locks(
    site: Site, command: str, lock: str
) -> None:
    options = _options(site, command)
    views = {path.name: path.read_bytes() for path in site.state.glob("*.json")}
    path = site.state / "lock" if lock == "state" else site.root / ".memfw.lock"
    with held(path):
        result = site.run(command, *options, "--timeout", "0.2")
        assert result.returncode == 12, result.stderr
        assert "LOCK: " in result.stderr and result.stdout == ""
    now = {path.name: path.read_bytes() for path in site.state.glob("*.json")}
    assert {name: now[name] for name in views} == views
    assert (site.state / "lock").exists()


# -- arguments -----------------------------------------------------------------

UNUSABLE = ["", "{}", "null", '{"event_count": 7, "last_hash": "']


@pytest.mark.parametrize("swapped", [False, True], ids=["in-order", "swapped"])
@pytest.mark.parametrize("value", UNUSABLE, ids=["empty", "object", "null", "cut-off"])
@pytest.mark.parametrize("broken", ["--started", "--published"])
def test_one_unusable_argument_does_not_cost_the_other_one(
    site: Site, broken: str, value: str, swapped: bool
) -> None:
    """The caller's copy of the 7 events is the only one, and it dies with the caller."""

    five = site.events()
    site.append(2)
    seven, copy = site.events(), receipt(site.hashes())
    site.put(five)
    arguments = [("--started", copy), ("--published", copy)]
    arguments = [(option, value if option == broken else text) for option, text in arguments]
    if swapped:
        arguments.reverse()
    result = site.run("finish", *(part for pair in arguments for part in pair))
    assert (result.returncode, result.stdout) == (10, "")
    for _ in range(2):
        assert site.code("start") == 10
    known = [record["checkpoint"]["event_count"] for record in site.records().values()]
    assert known.count(7) == 1, known  # the same evidence, whichever came first
    site.put(seven)
    site.ok("start")


# -- the state directory of the version before ---------------------------------


def _as_the_version_before(site: Site, views: dict[str, list[str] | str]) -> None:
    """Three files that are replaced in place, and nothing else."""

    for name in ("observations", "archive", "resolutions", "legacy"):
        shutil.rmtree(site.state / name, ignore_errors=True)
    for name in ("protocol", "lock"):
        (site.state / name).unlink(missing_ok=True)
    for name, content in views.items():
        text = content if isinstance(content, str) else receipt(content)
        site.view(name).write_text(text, encoding="utf-8")


def _imported(site: Site) -> dict[str, dict[str, Any]]:
    """Old file name -> the checkpoint that was taken over from it."""

    records = {**site.records("archive"), **site.records()}.values()
    imported = [record for record in records if record["kind"] == "legacy-import"]
    assert len({record["origin"]["file"] for record in imported}) == len(imported)
    return {record["origin"]["file"]: record["checkpoint"] for record in imported}


def test_records_of_the_version_before_are_taken_over(site: Site) -> None:
    site.append(3)
    chain = site.hashes()
    _as_the_version_before(site, {CHECKPOINT: chain[:5], START: chain[:7], PUBLISHED: chain[:6]})
    old = {name: site.view(name).read_bytes() for name in (CHECKPOINT, START, PUBLISHED)}
    before = site.events(), site.root.stat().st_ino, (site.root / ".memfw.lock").stat().st_ino
    site.ok("start")
    after = site.events(), site.root.stat().st_ino, (site.root / ".memfw.lock").stat().st_ino
    assert after == before
    assert _imported(site) == {name: json.loads(data) for name, data in old.items()}
    assert {path.name: path.read_bytes() for path in (site.state / "legacy").iterdir()} == old
    assert site.count(CHECKPOINT) == 7 and site.count(START) == 8
    assert not site.view(PUBLISHED).exists()

    site.sync()
    assert len(_imported(site)) == 3  # once
    assert site.chains() == [chain]


@pytest.mark.parametrize("live", ["a", "b"])
def test_old_records_that_contradict_each_other_are_not_decided_by_the_chain(
    site: Site, live: str
) -> None:
    """Whichever chain is there, the other record says that a chain was lost."""

    five = site.events()
    site.append(2)
    a, a_chain = site.events(), site.hashes()
    site.fork(five, 3)
    b, b_chain = site.events(), site.hashes()
    _as_the_version_before(site, {START: a_chain, PUBLISHED: b_chain})
    old = {name: site.view(name).read_bytes() for name in (START, PUBLISHED)}
    for events in (a, b, a) if live == "a" else (b, a, b):
        site.put(events)
        assert site.code("start") == 10
    assert {name: site.view(name).read_bytes() for name in old} == old
    imported = _imported(site)
    assert imported[START] == json.loads(receipt(a_chain))
    assert imported[PUBLISHED] == json.loads(receipt(b_chain))


@pytest.mark.parametrize("damage", ["{", "dangling"])
def test_an_old_record_that_cannot_be_read_stops_the_takeover(site: Site, damage: str) -> None:
    chain = site.hashes()
    _as_the_version_before(site, {START: chain, PUBLISHED: "{"})
    path = site.view(PUBLISHED)
    if damage == "dangling":
        path.unlink()
        path.symlink_to(site.state / "not-there")
    for _ in range(2):
        assert site.code("start") == 10
        assert path.is_symlink() if damage == "dangling" else path.read_text() == "{"
    assert _imported(site)[START] == json.loads(receipt(chain))  # what can be read is kept


def test_evidence_that_was_taken_away_is_not_an_empty_history(site: Site) -> None:
    """A state directory that has been in use without its observations proves nothing."""

    shutil.rmtree(site.state / "observations")
    for _ in range(2):
        assert site.code("start") == 10
    assert not (site.state / "observations").exists()


def test_a_state_directory_of_a_later_version_is_refused(site: Site) -> None:
    (site.state / "protocol").write_text('{"protocol": 3}', encoding="utf-8")
    assert site.code("start") == 10


@pytest.mark.parametrize("damage", ["cut-off", "edited", "dangling"])
def test_an_observation_that_cannot_be_trusted_stops_the_sync(site: Site, damage: str) -> None:
    path = site.state / "observations" / f"{site.id_of(site.hashes())}.json"
    data = path.read_bytes()
    if damage == "cut-off":
        path.write_bytes(data[:200])
    elif damage == "edited":  # the count and the digest say 5 events, the list has 4
        record = json.loads(data)
        record["chain_hashes"].pop()
        path.write_text(json.dumps(record), encoding="utf-8")
    else:
        path.unlink()
        path.symlink_to(site.state / "not-there")
    result = site.run("start")
    assert result.returncode == 10 and path.stem in result.stderr
    if damage == "dangling":
        path.unlink()
    path.write_bytes(data)
    site.ok("start")


# -- a person decides ----------------------------------------------------------


class Conflict:
    """7 events are on record, and the chain is another one with 8."""

    def __init__(self, site: Site) -> None:
        five = site.events()
        site.append(2)
        self.site, self.lost, self.lost_events = site, site.hashes(), site.events()
        site.ok("start")
        site.fork(five, 3)
        self.live, self.live_events = site.hashes(), site.events()
        assert site.code("start") == 10
        self.reason = site.base / "reason.txt"
        self.reason.write_text("restored from the wrong copy on purpose\n", encoding="utf-8")

    def resolve(self, keep: str, *options: str, fault: str = "") -> Any:
        reason = ["--reason-file", str(self.reason)]
        return self.site.run("resolve", "--keep-observation", keep, *reason, *options, fault=fault)

    def resolutions(self) -> dict[str, dict[str, Any]]:
        return self.site.records("resolutions")


@pytest.fixture
def conflict(site: Site) -> Conflict:
    return Conflict(site)


def test_resolve_accepts_the_chain_and_voids_what_it_lists(conflict: Conflict) -> None:
    site, before = conflict.site, conflict.site.evidence()
    keep, lost = site.id_of(conflict.live), site.id_of(conflict.lost)
    result = conflict.resolve(keep)
    assert result.returncode == 0, result.stderr
    assert lost in result.stdout
    site.assert_nothing_lost_since(before)

    ((name, resolution),) = conflict.resolutions().items()
    assert resolution["kept"] == keep and resolution["voided"] == [lost]
    digest = hashlib.sha256(conflict.reason.read_bytes()).hexdigest()
    assert resolution["reason_sha256"] == digest
    assert resolution["resolved_at"].endswith("Z") and resolution["operator"]

    after = site.evidence()
    site.sync()
    site.assert_nothing_lost_since(after)
    assert site.count(CHECKPOINT) == 8
    # From here on the accepted chain is the one that must not be lost.
    site.put(conflict.lost_events)
    assert site.code("start") == 10
    assert list(conflict.resolutions()) == [name]


def test_resolve_refuses_a_record_that_the_chain_does_not_contain(conflict: Conflict) -> None:
    site = conflict.site
    before = site.evidence()
    assert conflict.resolve(site.id_of(conflict.lost)).returncode == 10
    assert site.evidence() == before
    assert site.code("start") == 10
    # Once that chain is back, there is nothing left to decide.
    site.put(conflict.lost_events)
    site.ok("start")


def test_resolve_voids_nothing_that_it_does_not_list(conflict: Conflict) -> None:
    """The same events reported again, or others, are a new record and a new question."""

    site = conflict.site
    assert conflict.resolve(site.id_of(conflict.live)).returncode == 0
    site.ok("start")
    stale = receipt(conflict.lost)
    assert site.code("finish", "--started", stale, "--published", stale) == 10
    for _ in range(2):
        assert site.code("start") == 10
    assert conflict.resolve(site.id_of(conflict.live)).returncode == 0
    site.ok("start")
    assert len(conflict.resolutions()) == 2


def test_resolve_needs_a_reason_and_a_known_record(conflict: Conflict) -> None:
    site = conflict.site
    keep, before = site.id_of(conflict.live), site.evidence()
    assert site.code("resolve", "--keep-observation", keep) == 2
    assert site.code("resolve", "--reason-file", str(conflict.reason)) == 2
    assert conflict.resolve(f"{keep}x").returncode == 2
    assert conflict.resolve(f"../observations/{keep}").returncode == 2
    conflict.reason.write_text(" \n", encoding="utf-8")
    assert conflict.resolve(keep).returncode == 2
    conflict.reason.unlink()
    assert conflict.resolve(keep).returncode == 2
    assert site.evidence() == before
    assert site.code("start") == 10


def test_resolve_does_not_run_into_a_sync(conflict: Conflict) -> None:
    site = conflict.site
    keep, before = site.id_of(conflict.live), site.evidence()
    with site.stopped("start", at=("io.open", "events.state.json")):
        assert conflict.resolve(keep, "--timeout", "0.2").returncode == 12
    assert conflict.resolutions() == {} and site.evidence().keys() >= before.keys()


def test_resolve_can_accept_that_events_are_gone(site: Site) -> None:
    """The chain fell back and the lost events will not come back. That is a decision too."""

    five = site.events()
    site.append(2)
    seven = site.hashes()
    site.ok("start")
    site.put(five)
    assert site.code("start") == 10
    reason = site.base / "reason.txt"
    reason.write_text("the disk with the last two events is gone\n", encoding="utf-8")
    keep = site.id_of(site.hashes())
    site.ok("resolve", "--keep-observation", keep, "--reason-file", str(reason))
    site.sync()
    assert site.count(CHECKPOINT) == 5
    assert seven in site.chains()  # voided, not deleted


def test_resolve_does_not_take_an_empty_record_for_a_confirmation(conflict: Conflict) -> None:
    """A record without events is in every chain, so it does not say which one is right."""

    site = conflict.site
    events = site.events()
    for name in CHAIN:
        (site.root / name).unlink()
    Repository(site.root).init()
    assert site.code("start") == 10
    empty = site.id_of([])
    site.put(events)
    assert conflict.resolve(empty).returncode == 10
    assert site.code("start") == 10


@pytest.mark.parametrize("damage", ["{", "dangling"])
def test_resolve_sets_an_unreadable_view_aside(site: Site, damage: str) -> None:
    path = site.view(PUBLISHED)
    if damage == "dangling":
        path.symlink_to(site.state / "not-there")
    else:
        path.write_text(damage, encoding="utf-8")
    assert site.code("start") == 10
    reason = site.base / "reason.txt"
    reason.write_text("a file that was cut off by a crash\n", encoding="utf-8")
    keep = site.id_of(site.hashes())
    site.ok("resolve", "--keep-observation", keep, "--reason-file", str(reason))
    assert not path.exists() and not path.is_symlink()
    assert [entry.name for entry in (site.state / "legacy").glob(f"{PUBLISHED}*")]
    site.sync()


def test_resolve_without_a_conflict_changes_nothing(site: Site) -> None:
    before = site.evidence()
    reason = site.base / "reason.txt"
    reason.write_text("just looking\n", encoding="utf-8")
    keep = site.id_of(site.hashes())
    assert "nothing" in site.ok("resolve", "--keep-observation", keep, "--reason-file", str(reason))
    assert site.evidence() == before


# -- more ways to come to grief ------------------------------------------------


def test_finish_cannot_delete_a_strong_timeout_receipt_after_reading_the_chain(site: Site) -> None:
    """A weak finisher that already read A5 cannot delete a timed-out A7 handoff."""

    five, weak = site.events(), site.ok("start")
    checkpoint = site.view(CHECKPOINT).read_bytes()
    start_view = site.view(START).read_bytes()
    site.append(2)
    seven, strong = site.events(), site.ok("publish", "--started", weak)

    site.put(five)
    site.view(CHECKPOINT).write_bytes(checkpoint)
    site.view(START).write_bytes(start_view)
    site.view(PUBLISHED).unlink(missing_ok=True)

    with site.stopped(
        "finish", "--started", weak, "--published", weak, at=("io.open", "events.state.json")
    ) as holder:
        late = site.run("finish", "--started", weak, "--published", strong, "--timeout", "0.15")
        assert late.returncode == 12, late.stderr
    assert holder.code == 10, holder.output
    for _ in range(2):
        assert site.code("start") == 10
    site.put(seven)
    assert site.code("start") == 0


def test_legacy_views_and_journal_share_one_complete_migration_batch(site: Site) -> None:
    chain = site.hashes()
    _as_the_version_before(
        site,
        {CHECKPOINT: chain, START: chain, PUBLISHED: chain},
    )
    originals = {name: site.view(name).read_bytes() for name in (CHECKPOINT, START, PUBLISHED)}
    journal = {
        "generation": "20261226T000000000000Z",
        "phase": "committed",
        "had": [],
        "kept": json.loads(receipt(chain)),
    }
    site.view("journal.json").write_text(json.dumps(journal), encoding="utf-8")

    site.ok("start")

    records = {**site.records("archive"), **site.records()}
    imported = {
        record["origin"]["file"]: record
        for record in records.values()
        if record["kind"] == "legacy-import"
        and record["origin"].get("file") in {*originals, "journal.json"}
    }
    assert set(imported) == {*originals, "journal.json"}
    assert len({record["run_id"] for record in imported.values()}) == 1
    for record in imported.values():
        assert record["chain_hashes"] == chain
    legacy = [path.read_bytes() for path in (site.state / "legacy").iterdir()]
    assert all(original in legacy for original in originals.values())


def test_pending_legacy_claim_is_completed_after_its_chain_returns(site: Site) -> None:
    five = site.events()
    site.append(2)
    seven, seven_events = site.hashes(), site.events()
    _as_the_version_before(site, {CHECKPOINT: seven, START: seven})
    originals = {name: site.view(name).read_bytes() for name in (CHECKPOINT, START)}

    site.put(five)
    assert site.code("start") == 10
    assert {name: site.view(name).read_bytes() for name in originals} == originals
    assert not site.view("protocol").exists()

    site.put(seven_events)
    result = site.run("start")

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["event_count"] == 7
    marker = json.loads(site.view("protocol").read_text(encoding="utf-8"))
    assert marker["protocol"] == 2
    legacy = {path.name: path.read_bytes() for path in (site.state / "legacy").iterdir()}
    assert legacy == originals


def test_the_legacy_publish_journal_is_taken_over_before_recovery(site: Site) -> None:
    chain = site.hashes()
    _as_the_version_before(site, {})
    journal = {
        "generation": "20261226T000000000000Z",
        "phase": "committed",
        "had": [],
        "kept": json.loads(receipt(chain)),
    }
    site.view("journal.json").write_text(json.dumps(journal), encoding="utf-8")

    site.ok("start")

    records = {**site.records("archive"), **site.records()}
    imported = [record for record in records.values() if record["kind"] == "legacy-import"]
    assert any(record["origin"].get("file") == "journal.json" for record in imported)
    assert chain in site.chains() or chain in site.chains("archive")
    assert site.count(CHECKPOINT) == len(chain)


@pytest.mark.parametrize("protocol", ['{"protocol": 3}', "{", "{}"])
def test_an_unknown_or_damaged_state_protocol_is_refused(site: Site, protocol: str) -> None:
    path = site.state / "protocol"
    before = site.evidence()
    path.write_text(protocol, encoding="utf-8")
    damaged = path.read_bytes()
    assert site.code("start") == 10
    assert path.read_bytes() == damaged
    assert site.evidence() == before


def test_a_partial_resolution_cannot_waive_a_fork_observation(conflict: Conflict) -> None:
    site = conflict.site
    lost_id = site.id_of(conflict.lost)
    # Remove compatibility views so they cannot create a separate pending claim
    # that masks whether the malformed resolution itself was trusted.
    site.view(START).unlink(missing_ok=True)
    site.view(PUBLISHED).unlink(missing_ok=True)
    resolution = site.state / "resolutions" / "partial.json"
    resolution.write_text(json.dumps({"voided": [lost_id]}), encoding="utf-8")
    damaged = resolution.read_bytes()

    result = site.run("start")

    assert result.returncode == 10, result.stderr
    assert resolution.read_bytes() == damaged
    assert lost_id in site.records() or lost_id in site.records("archive")


def test_resolve_replaces_a_conflicting_checkpoint_view_without_recreating_conflict(
    conflict: Conflict,
) -> None:
    site = conflict.site
    keep = site.id_of(conflict.live)
    before = set(site.records()) | set(site.records("archive"))
    site.view(CHECKPOINT).write_text(receipt(conflict.lost), encoding="utf-8")

    result = conflict.resolve(keep)

    assert result.returncode == 0, result.stderr
    resolutions = conflict.resolutions()
    assert len(resolutions) == 1
    voided = set(next(iter(resolutions.values()))["voided"])
    records = {**site.records("archive"), **site.records()}
    for record_id, record in records.items():
        if record_id not in before and record["checkpoint"] == json.loads(receipt(conflict.lost)):
            assert record_id in voided
    site.ok("start")


def test_a_scalar_handoff_stays_bounded_across_active_and_archived_checks(site: Site) -> None:
    site.append(1)  # nobody has put the sixth event on record yet
    claim = receipt(site.hashes())
    with held(site.root / ".memfw.lock"):
        result = site.run("finish", "--started", "null", "--published", claim, "--timeout", "0.15")
    assert result.returncode == 12, result.stderr
    pending = [
        (record_id, record)
        for record_id, record in site.records().items()
        if record["kind"] == "handoff"
        and record["chain_hashes"] is None
        and record["checkpoint"] == json.loads(claim)
    ]
    assert len(pending) == 1
    source_id = pending[0][0]
    saved = (site.state / "observations" / f"{source_id}.json").read_bytes()

    for _ in range(3):
        site.sync()

    records = {**site.records("archive"), **site.records()}
    assert source_id in records
    assert records[source_id]["chain_hashes"] is None
    assert records[source_id]["checkpoint"] == json.loads(claim)
    path = site.state / "archive" / f"{source_id}.json"
    assert path.is_file() and path.read_bytes() == saved
    confirmations = [
        record for record in records.values() if record["origin"].get("source_id") == source_id
    ]
    assert len(confirmations) <= 1


def test_failed_checkpoint_write_keeps_a_resolved_refused_chain_authoritative(
    conflict: Conflict,
) -> None:
    site = conflict.site
    keep = site.id_of(conflict.live)
    result = conflict.resolve(keep, fault=fails("os.replace", CHECKPOINT))
    assert result.returncode == 11, result.stderr

    ((resolution_id, resolution),) = conflict.resolutions().items()
    assert resolution["kept"] == keep
    assert resolution_id
    for name in (CHECKPOINT, START, PUBLISHED):
        site.view(name).unlink(missing_ok=True)

    site.put(conflict.lost_events)
    for _ in range(2):
        assert site.code("start") == 10
    site.put(conflict.live_events)
    site.ok("start")


def test_resolve_refuses_an_unknown_state_protocol_without_mutation(conflict: Conflict) -> None:
    site = conflict.site
    keep = site.id_of(conflict.live)
    marker = site.view("protocol")
    marker.write_text('{"protocol": 3}', encoding="utf-8")
    before, marker_bytes = site.evidence(), marker.read_bytes()

    result = conflict.resolve(keep)

    assert result.returncode == 10, result.stderr
    assert conflict.resolutions() == {}
    assert site.evidence() == before
    assert marker.read_bytes() == marker_bytes


def test_resolve_waits_for_the_sibling_sync_lock(conflict: Conflict) -> None:
    site = conflict.site
    keep, before = site.id_of(conflict.live), site.evidence()
    with held(site.state.parent / ".fleet-vault-sync.lock"):
        result = conflict.resolve(keep, "--timeout", "0.2")
    assert result.returncode == 12, result.stderr
    assert conflict.resolutions() == {}
    assert site.evidence() == before


def test_verify_takes_the_state_lock_only_for_a_state_checkpoint(site: Site) -> None:
    external = site.base / "external-checkpoint.json"
    shutil.copy2(site.view(CHECKPOINT), external)
    command = [
        sys.executable,
        str(PUBLISHER),
        "verify",
        str(site.root),
        "--against",
    ]
    with held(site.state / "lock"):
        state_result = subprocess.run(
            [*command, str(site.view(CHECKPOINT)), "--timeout", "0.15"],
            env=site._environment(),
            capture_output=True,
            text=True,
            timeout=120,
        )
        external_result = subprocess.run(
            [*command, str(external), "--timeout", "0.15"],
            env=site._environment(),
            capture_output=True,
            text=True,
            timeout=120,
        )
    assert state_result.returncode == 12 and "LOCK:" in state_result.stderr
    assert external_result.returncode == 0, external_result.stderr


def test_resolve_closes_a_publish_that_was_killed_before_the_fork(site: Site) -> None:
    """The journal says 7 events, so it would refuse the accepted chain for ever."""

    five, staged = site.events(), site.base / "staged"
    site.append(2)
    write_memories(staged / "memories", {"m0": "buffalo"})
    MemoryIndex(staged / "index.sqlite3").rebuild(Repository(staged))
    old = sorted(path.name for path in (site.root / "memories").iterdir())
    dies = """
def die(paths):
    if "/concepts" in paths:
        os._exit(9)
intercept(os, "replace", die)
"""
    assert site.code("publish", fault=dies) == 9
    assert site.view("journal.json").exists()
    site.fork(five, 3)
    assert site.code("start") == 10
    assert sorted(path.name for path in (site.root / "memories").iterdir()) == old
    reason = site.base / "reason.txt"
    reason.write_text("the fork is the one to keep\n", encoding="utf-8")
    keep = site.id_of(site.hashes())
    site.ok("resolve", "--keep-observation", keep, "--reason-file", str(reason))
    assert not site.view("journal.json").exists()
    assert (site.state / "legacy" / "journal.json").exists()
    assert sorted(path.name for path in (site.root / "memories").iterdir()) == old
    site.sync()
    assert site.count(CHECKPOINT) == 8


def test_an_archive_without_its_cover_stops_the_sync(site: Site) -> None:
    """What is archived is not checked any more, because a longer record stands for it."""

    site.append(2)
    site.sync()
    assert site.records("archive")
    (cover,) = (site.state / "observations").glob("*.json")
    aside = cover.rename(site.base / cover.name)
    for name in (CHECKPOINT, START, PUBLISHED):
        site.view(name).unlink(missing_ok=True)
    assert site.code("start") == 10
    aside.rename(cover)
    site.ok("start")


def test_records_are_archived_only_if_checkpoint_json_covers_them(site: Site) -> None:
    site.append(2)
    started = site.ok("start")
    published = site.ok("publish", "--started", started)
    site.append(1)
    before = site.records()
    fault = fails("os.replace", CHECKPOINT)
    assert site.code("finish", "--started", started, "--published", published, fault=fault) == 13
    assert before.keys() < site.records().keys()  # the new one was added, and none has left
    site.ok("finish", "--started", started, "--published", published)
    assert site.chains() == [site.hashes()]
    assert before.keys() <= site.records("archive").keys()


#: SIGKILL right before the nth change of a file name that contains ``target``.
KILL = """
def kill(paths, left=[{nth}]):
    if {target!r} in paths:
        left[0] -= 1
        if not left[0]:
            os.kill(os.getpid(), 9)
for _m, _n in ((os, "replace"), (os, "rename"), (os, "link"), (os, "unlink")):
    intercept(_m, _n, kill)
"""


def _resolve(site: Site, keep: str) -> subprocess.CompletedProcess[str]:
    reason = site.base / "reason.txt"
    reason.write_text("looked at both\n", encoding="utf-8")
    return site.run("resolve", "--keep-observation", keep, "--reason-file", str(reason))


def _ids_in_the_live_chain(site: Site) -> list[str]:
    live = site.hashes()
    records = {**site.records("archive"), **site.records()}
    chains = {name: record["chain_hashes"] for name, record in records.items()}
    return [name for name, chain in chains.items() if chain and live[: len(chain)] == chain]


def test_a_conflict_found_at_the_takeover_can_be_resolved(site: Site) -> None:
    five = site.events()
    site.append(2)
    a = site.hashes()
    site.fork(five, 3)
    _as_the_version_before(site, {CHECKPOINT: a, START: a})
    result = site.run("start")
    assert result.returncode == 10
    ids = _ids_in_the_live_chain(site)
    assert ids, (
        f"no ID that --keep-observation would accept: {list(site.records())} / {result.stderr}"
    )
    assert _resolve(site, ids[-1]).returncode == 0
    site.sync()


def test_an_unreadable_record_does_not_cost_the_receipt_of_a_failing_run(site: Site) -> None:
    five = site.events()
    site.append(2)
    strong = receipt(site.hashes())
    site.put(five)
    path = next((site.state / "observations").glob("*.json"))
    data = path.read_bytes()
    path.write_bytes(data[:100])
    result = site.run("finish", "--started", strong, "--published", strong)
    assert result.returncode == 10
    path.write_bytes(data)  # the person repairs the damaged file
    known = [r["checkpoint"]["event_count"] for r in site.records().values()]
    assert site.code("start") == 10, f"7 events were reported, on record: {known}; {result.stderr}"


def test_what_the_last_check_read_is_on_record_when_it_refuses_the_view(site: Site) -> None:
    site.append(2)
    started = site.ok("start")
    published = site.ok("publish", "--started", started)
    seven = site.events()
    site.append(3)
    site.view(CHECKPOINT).unlink()
    assert site.code("finish", "--started", started, "--published", published) == 10
    site.put(seven)
    assert site.code("start") == 10


@pytest.mark.parametrize("command", ["takeover", "finish", "resolve"])
def test_a_kill_at_any_step_loses_nothing(site: Site, tmp_path: Path, command: str) -> None:
    five = site.events()
    site.append(2)
    chain = site.hashes()
    options: list[str] = []
    if command == "takeover":
        _as_the_version_before(site, {CHECKPOINT: chain[:5], START: chain, PUBLISHED: chain[:6]})
        name = "start"
    elif command == "finish":
        started = site.ok("start")
        options = ["--started", started, "--published", site.ok("publish", "--started", started)]
        site.append(1)
        name = "finish"
    else:
        site.ok("start")
        site.fork(five, 3)
        assert site.code("start") == 10
        reason = site.base / "reason.txt"
        reason.write_text("why\n", encoding="utf-8")
        options = [
            "--keep-observation",
            _ids_in_the_live_chain(site)[-1],
            "--reason-file",
            str(reason),
        ]
        name = "resolve"
    whole = site.events()
    problems = []
    for nth in range(1, 60):
        copy = tmp_path / f"copy{nth}"
        shutil.copytree(site.base, copy, symlinks=True)
        one = Site(copy)
        killed = one.run(name, *options, fault=KILL.format(target="", nth=nth))
        if killed.returncode != -9:
            assert killed.returncode == 0, killed.stderr
            break
        if command != "resolve":
            one.put(five)
            if one.code("start") != 10:
                problems.append((nth, "the shorter chain was accepted"))
            one.put(whole)
        code = one.run("start")
        if code.returncode not in ((0,) if command != "resolve" else (0, 10)):
            problems.append((nth, f"start {code.returncode}: {code.stderr[:200]}"))
        if command == "resolve" and code.returncode == 10:
            again = one.run(name, *options)
            if again.returncode != 0 or one.code("start") != 0:
                problems.append((nth, f"resolve again {again.returncode}: {again.stderr[:200]}"))
        shutil.rmtree(copy)
    else:
        pytest.fail("never finished")
    assert not problems, problems


def test_the_archive_is_kept_but_not_read(site: Site) -> None:
    """It only ever grows, so the cost of a sync must not depend on it."""

    site.append(2)
    site.sync()
    stray = site.state / "archive" / "20260101T000000000000Z-not-a-record.json"
    stray.write_text("{", encoding="utf-8")
    before = site.evidence()
    site.append(1)
    site.sync()
    site.assert_nothing_lost_since(before)


# -- exit status ---------------------------------------------------------------

LINK, REPLACE = "os.link", "os.replace"
#: Command, what is behind before it runs, the call that fails, its target, exit status.
FAULTS = [
    ("start", LINK, "/observations/", 11),
    ("start", REPLACE, START, 11),
    ("start", REPLACE, CHECKPOINT, 13),
    ("publish", LINK, "/observations/", 11),
    ("publish", REPLACE, "journal.json", 11),
    ("publish", REPLACE, CHECKPOINT, 13),
    ("publish", LINK, "/archive/", 13),
    ("finish", LINK, "/observations/", 13),
    ("finish", REPLACE, CHECKPOINT, 13),
    ("finish", LINK, "/archive/", 13),
    ("resolve", LINK, "/resolutions/", 11),
    ("resolve", REPLACE, CHECKPOINT, 11),
]


@needs_permissions
def test_a_last_check_that_cannot_be_made_does_not_mean_unpublished(site: Site) -> None:
    started = site.ok("start")
    published = site.ok("publish", "--started", started)
    lock = site.root / ".memfw.lock"
    mode = lock.stat().st_mode
    lock.chmod(0)
    result = site.run("finish", "--started", started, "--published", published)
    lock.chmod(mode)
    assert (result.returncode, result.stdout) == (13, ""), result.stderr
    site.sync()


@pytest.mark.parametrize(("command", "call", "target", "code"), FAULTS)
def test_a_full_disk_has_one_exit_status_for_each_command(
    site: Site, command: str, call: str, target: str, code: int
) -> None:
    """13 only where content of a publish is live; and what was read before is still known."""

    if command == "resolve":
        conflict = Conflict(site)
        result = conflict.resolve(site.id_of(conflict.live), fault=fails(call, target))
        assert result.returncode == code, result.stderr
        assert conflict.resolve(site.id_of(conflict.live)).returncode == 0
        site.sync()
        return
    five = site.events()
    site.append(2)
    options: list[str] = []
    if command != "start":
        options = ["--started", site.ok("start")]
        site.append(1)
    if command == "finish":
        options += ["--published", site.ok("publish", *options)]
        site.append(1)
    if (command, target) == ("start", CHECKPOINT):
        site.ok("start")  # checkpoint.json is behind this record
    result = site.run(command, *options, fault=fails(call, target))
    assert (result.returncode, result.stdout) == (code, ""), result.stderr
    known, whole = len(site.hashes()), site.events()
    if target != "/observations/":
        assert max(len(chain) for chain in site.chains()) == known
        site.put(five)
        assert site.code("start") == 10
        site.put(whole)
    site.sync()
    assert site.count(CHECKPOINT) == known


def test_the_exit_status_of_each_command_is_documented() -> None:
    table = re.findall(r"(?m)^\| `(\w+)` \|(.+)\|$", DOCUMENT.read_text(encoding="utf-8"))
    documented = {
        (command, code)
        for command, row in table
        for code, cell in zip((10, 11, 12, 13), row.split("|"), strict=False)
        if cell.strip(" -")
    }
    tested = {(command, code) for command, _, _, code in FAULTS}
    assert tested <= documented
    assert {(command, code) for command in COMMANDS for code in (10, 12)} <= documented


# -- the other commands --------------------------------------------------------


def test_an_acceptance_checkpoint_is_not_written_into_the_state_directory(site: Site) -> None:
    """There it would be a view of the sync, changed without its lock."""

    before = site.view(CHECKPOINT).read_bytes()
    site.append(1)
    command = [sys.executable, str(PUBLISHER), "checkpoint", str(site.root), "--out"]
    for name in (CHECKPOINT, "mine.json", "observations/mine.json"):
        result = subprocess.run(
            [*command, str(site.state / name)], env=site._environment(), capture_output=True
        )
        assert result.returncode == 11
    assert site.view(CHECKPOINT).read_bytes() == before
    assert not site.view("mine.json").exists()


# -- a fork that only the caller's receipts contradict --------------------------

#: The process ends in the middle of a publish: its journal says ``publishing``.
_DIES = """
def die(paths):
    if "/concepts" in paths:
        os._exit(9)
intercept(os, "replace", die)
"""
STATES = ["legacy", "committed", "publishing", "settled"]


def _refused_fork(site: Site, state: str, command: str) -> dict[str, bytes]:
    """``start`` reads chain A. Then an older state directory and chain B are put back.

    What is on the disk fits B: only the receipts in the caller's memory tell of A. The
    command must refuse B. Returns the files of A; the vault holds B.
    """

    site.append(1)
    common, saved = site.events(), site.base / "saved"
    if state == "legacy":
        _as_the_version_before(site, {CHECKPOINT: site.hashes()[:5]})
    elif state == "settled":
        site.sync()
    else:
        fault, code = (fails("os.replace", CHECKPOINT), 13) if state == "committed" else (_DIES, 9)
        assert site.code("publish", "--started", site.ok("start"), fault=fault) == code
        assert json.loads(site.view("journal.json").read_text(encoding="utf-8"))["phase"] == state
    shutil.copytree(site.state, saved)

    site.append(2)
    a, chain = site.events(), site.hashes()
    options = ["--started", site.ok("start")]
    if command == "finish":
        options += ["--published", site.ok("publish", *options)]
    shutil.rmtree(site.state)
    saved.rename(site.state)
    site.fork(common, 2)
    assert site.hashes()[:6] == chain[:6] and site.hashes() != chain

    result = site.run(command, *options)
    assert (result.returncode, result.stdout) == (10, ""), result.stderr
    records = site.records()
    fork = [r["kind"] for r in records.values() if r["chain_hashes"] == site.hashes()]
    assert fork == ["refused"]  # there to be looked at, and it binds nobody
    receipts = [r["checkpoint"] for r in records.values() if r["kind"] == "handoff"]
    assert json.loads(receipt(chain)) in receipts
    assert site.code("start") == 10
    return a


@pytest.mark.parametrize("command", ["publish", "finish"])
@pytest.mark.parametrize("state", STATES)
def test_a_fork_that_the_receipt_refuses_binds_no_later_run(
    site: Site, state: str, command: str
) -> None:
    """Restoring the events is all that is needed, wherever the command met the fork."""

    a = _refused_fork(site, state, command)
    site.put(a)
    for _ in range(2):
        site.sync()
    assert site.count(CHECKPOINT) == 8
    assert not site.view("journal.json").exists()


@pytest.mark.parametrize("command", ["publish", "finish"])
@pytest.mark.parametrize("state", STATES)
def test_a_fork_that_the_receipt_refuses_can_still_be_accepted(
    site: Site, state: str, command: str
) -> None:
    _refused_fork(site, state, command)
    resolved = _resolve(site, site.id_of(site.hashes()))
    assert resolved.returncode == 0, resolved.stderr
    for _ in range(2):
        site.sync()
    assert site.count(CHECKPOINT) == 8


# -- the script ----------------------------------------------------------------

VIEW = {f"m{number}": f"original body {number}" for number in range(12)}
needs_rsync = pytest.mark.skipif(
    shutil.which("rsync") is None or not Path("/usr/bin/python3").exists(),
    reason="the sync script needs rsync and /usr/bin/python3",
)


@pytest.fixture
def host(tmp_path: Path) -> SyncHost:
    host = SyncHost(tmp_path)
    host.publish_view(VIEW)
    return host


def _ok(host: SyncHost, **extra: str) -> str:
    result = host.run(CANDIDATE, **extra)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def _log_remote_calls(host: SyncHost, log: Path) -> None:
    for tool in ("rsync", "ssh"):
        stub = host.stubs / tool
        body = stub.read_text(encoding="utf-8").removeprefix("#!/bin/bash\n")
        stub.write_text(f"#!/bin/bash\necho \"{tool} $*\" >> '{log}'\n{body}", encoding="utf-8")


@needs_rsync
@pytest.mark.parametrize(("moment", "code"), [("pull", 20), ("cleanup", 13)])
def test_history_that_falls_back_during_a_failing_sync_is_missed_by_the_next(
    host: SyncHost, tmp_path: Path, moment: str, code: int
) -> None:
    """The chain and the views go back to 5 events, and the sync ends before its last check.

    ``pull``: START read 7 events, then rsync fails. ``cleanup``: the publish has kept 7
    events, then the staging directory cannot be removed.
    """

    _ok(host)
    append_access(host.vault, 5)
    _ok(host)
    five = {name: (host.vault / name).read_bytes() for name in CHAIN}
    saved = tmp_path / "saved"
    saved.mkdir()
    for name, data in five.items():
        (saved / name).write_bytes(data)
    weak = (host.state / CHECKPOINT).read_bytes()
    (saved / CHECKPOINT).write_bytes(weak)
    append_access(host.vault, 2)
    seven = {name: (host.vault / name).read_bytes() for name in CHAIN}

    falls_back = "\n".join(
        [f"cp '{saved / name}' '{host.vault / name}'" for name in CHAIN]
        + [f"cp '{saved / CHECKPOINT}' '{host.state / name}'" for name in (CHECKPOINT, START)]
    )
    staging = host.data / "fleet-vault.next"
    rsync = (host.stubs / "rsync").read_text(encoding="utf-8")
    if moment == "pull":
        body = rsync.removeprefix("#!/bin/bash\n")
        guard = f'case "$*" in *"/view/"*) {falls_back}\nexit 23 ;; esac\n'
        (host.stubs / "rsync").write_text(f"#!/bin/bash\n{guard}{body}", encoding="utf-8")
    else:  # the staging directory is there only at the end
        guard = f"case \"$*\" in *'{staging}') if [ -d '{staging}' ]; then {falls_back}\nexit 1; fi"
        host._script(host.stubs / "rm", f'#!/bin/bash\n{guard} ;; esac\nexec /bin/rm "$@"\n')
    result = host.run(CANDIDATE)
    assert result.returncode == code, result.stdout + result.stderr
    assert len(hashes(host.vault)) == 5

    (host.stubs / "rsync").write_text(rsync, encoding="utf-8")
    (host.stubs / "rm").unlink(missing_ok=True)
    calls = tmp_path / "calls.log"
    _log_remote_calls(host, calls)
    for _ in range(2):
        result = host.run(CANDIDATE)
        assert result.returncode == 10, result.stdout + result.stderr
        assert not calls.exists(), calls.read_text()
    for name, data in seven.items():
        (host.vault / name).write_bytes(data)
    _ok(host)
    assert len(hashes(host.vault)) == 7


_PROBE = """
import contextlib, io, runpy, sys
from pathlib import Path
command, log = sys.argv[1], Path({log!r})
if command in ("publish", "finish"):
    with log.open("a") as stream:
        stream.write(command + " " + sys.argv[sys.argv.index("--started") + 1] + "\\n")
if command != "start":
    runpy.run_path({publisher!r}, run_name="__main__")
text = io.StringIO()
with contextlib.redirect_stdout(text), contextlib.suppress(SystemExit):
    runpy.run_path({publisher!r}, run_name="__main__")
log.write_text("start " + text.getvalue())
(Path(sys.argv[3]) / "sync-start.json").write_bytes(Path({weak!r}).read_bytes())
sys.stdout.write(text.getvalue())
"""


@needs_rsync
def test_the_script_passes_on_what_start_printed(host: SyncHost, tmp_path: Path) -> None:
    """The START file says 5 events as soon as ``start`` is over. Nobody may ask it."""

    _ok(host)
    append_access(host.vault, 5)
    _ok(host)
    weak, log = tmp_path / "weak.json", tmp_path / "started.log"
    shutil.copy2(host.state / CHECKPOINT, weak)
    append_access(host.vault, 2)
    probe = tmp_path / "probe.py"
    values = {"log": str(log), "weak": str(weak), "publisher": str(PUBLISHER)}
    probe.write_text(_PROBE.format(**values), encoding="utf-8")
    assert "kept 7 events" in _ok(host, FLEET_SYNC_PUBLISHER=str(probe))
    lines = [line.split(" ", 1) for line in log.read_text(encoding="utf-8").splitlines()]
    assert [command for command, _ in lines] == ["start", "publish", "finish"]
    assert len({text for _, text in lines}) == 1 and json.loads(lines[0][1])["event_count"] == 7


#: A publisher from before the protocol, as far as the script can see at its start.
_OLD_PUBLISHER = """
import argparse
parser = argparse.ArgumentParser()
commands = parser.add_subparsers(dest="command", required=True)
for name in ("start", "publish", "finish", "count", "ledger"):
    commands.add_parser(name)
parser.parse_known_args()
print("null")
"""
#: The script from before the protocol, up to its first remote call.
_OLD_SCRIPT = """#!/bin/bash
set -euo pipefail
STATE=$HOME/.local/share/memfw/fleet-vault-sync-state; DST=$HOME/.local/share/memfw/fleet-vault
mkdir -p "$STATE"
started=$("$FLEET_SYNC_VENV/bin/python" -I "$FLEET_SYNC_PUBLISHER" start "$DST" "$STATE") || exit $?
rsync -a "$FLEET_SYNC_VIEW_SRC" "$DST.next/"
"""


@needs_rsync
@pytest.mark.parametrize("answer", ["old", "print(1)", "print()", "print(2); raise SystemExit(1)"])
def test_a_publisher_of_another_version_is_not_used(
    host: SyncHost, tmp_path: Path, answer: str
) -> None:
    """Found out at the publish, candidates would already be at the authority."""

    calls, publisher = tmp_path / "calls.log", tmp_path / "elsewhere.py"
    _log_remote_calls(host, calls)
    publisher.write_text(_OLD_PUBLISHER if answer == "old" else answer, encoding="utf-8")
    result = host.run(CANDIDATE, FLEET_SYNC_PUBLISHER=str(publisher))
    assert result.returncode == 2, result.stdout + result.stderr
    assert " FAIL " in result.stdout and "protocol" in result.stdout
    assert not calls.exists() and not host.state.exists()


@needs_rsync
def test_a_script_of_the_version_before_stops_at_its_first_command(
    host: SyncHost, tmp_path: Path
) -> None:
    _ok(host)
    calls, script = tmp_path / "calls.log", tmp_path / "old.sh"
    _log_remote_calls(host, calls)
    script.write_text(_OLD_SCRIPT, encoding="utf-8")
    result = host.run(script, FLEET_SYNC_PUBLISHER=str(PUBLISHER))
    assert result.returncode == 2, result.stdout + result.stderr
    assert "protocol" in result.stderr
    assert not calls.exists() and not (host.state / START).exists()


@needs_rsync
@pytest.mark.parametrize("text", ["", "started", "[]"])
def test_a_start_without_a_checkpoint_stops_the_script(
    host: SyncHost, tmp_path: Path, text: str
) -> None:
    """The publish would refuse it, but only after the candidates were sent."""

    _ok(host)
    append_access(host.vault, 2)
    (host.vault / "_candidates" / "remember" / "mine.md").write_text("mine\n")
    calls, publisher = tmp_path / "calls.log", tmp_path / "publisher.py"
    _log_remote_calls(host, calls)
    publisher.write_text(
        f"import runpy, sys\nif sys.argv[1] == 'start':\n    print({text!r})\n    sys.exit(0)\n"
        f"runpy.run_path({str(PUBLISHER)!r}, run_name='__main__')\n",
        encoding="utf-8",
    )
    result = host.run(CANDIDATE, FLEET_SYNC_PUBLISHER=str(publisher))
    assert result.returncode == 10, result.stdout + result.stderr
    assert " FAIL " in result.stdout and not calls.exists()


@needs_rsync
def test_the_script_can_be_resolved_and_goes_on(host: SyncHost, tmp_path: Path) -> None:
    """From the FAIL line to the next ok line, with nothing but what the document says."""

    _ok(host)
    append_access(host.vault, 5)
    _ok(host)
    for name in CHAIN:
        (host.vault / name).unlink()
    Repository(host.vault).init()
    append_access(host.vault, 6)
    result = host.run(CANDIDATE)
    assert result.returncode == 10
    ((kept,),) = [re.findall(r"on record as (\S+?)[.;,]?(?:\s|$)", result.stderr)]
    reason = tmp_path / "why.txt"
    reason.write_text("the vault was rebuilt\n", encoding="utf-8")
    command = [sys.executable, str(PUBLISHER), "resolve", str(host.vault), str(host.state)]
    command += ["--keep-observation", kept, "--reason-file", str(reason)]
    environment = {**os.environ, "PYTHONPATH": os.pathsep.join(map(str, SOURCES))}
    resolved = subprocess.run(command, env=environment, capture_output=True, text=True)
    assert resolved.returncode == 0, resolved.stderr
    assert "kept 6 events" in _ok(host)


@needs_rsync
def test_a_sibling_sync_lock_stops_the_shell_before_remote_calls(
    host: SyncHost, tmp_path: Path
) -> None:
    calls = tmp_path / "calls.log"
    _log_remote_calls(host, calls)
    with held(host.data / ".fleet-vault-sync.lock"):
        result = host.run(CANDIDATE)
    assert result.returncode == 12, result.stdout + result.stderr
    assert "another fleet vault sync is running" in result.stdout
    assert not calls.exists()


@needs_rsync
@pytest.mark.parametrize("state", ["legacy", "committed"])
def test_the_script_goes_on_once_the_events_are_back_after_a_refused_fork(
    host: SyncHost, tmp_path: Path, state: str
) -> None:
    """While the script pulls, an older state directory and another chain are put back."""

    _ok(host)
    append_access(host.vault, 5)
    _ok(host)
    append_access(host.vault, 1)
    saved = tmp_path / "saved"
    if state == "legacy":
        saved.mkdir()
        shutil.copy2(host.state / CHECKPOINT, saved)
    else:
        broken = tmp_path / "broken.py"
        fault = _FAULTY.format(fault=fails("os.replace", CHECKPOINT))
        broken.write_text(
            f"import sys\nsys.argv.insert(1, {str(PUBLISHER)!r})\n{fault}", encoding="utf-8"
        )
        assert host.run(CANDIDATE, FLEET_SYNC_PUBLISHER=str(broken)).returncode == 13
        shutil.copytree(host.state, saved)
        assert (saved / "journal.json").exists()

    def events() -> dict[str, bytes]:
        return {name: (host.vault / name).read_bytes() for name in CHAIN}

    def put(files: dict[str, bytes]) -> None:
        for name, data in files.items():
            (host.vault / name).write_bytes(data)

    common, other = events(), tmp_path / "other"
    append_access(host.vault, 2)
    other.mkdir()
    for name, data in events().items():
        (other / name).write_bytes(data)
    put(common)
    append_access(host.vault, 2)
    a, chain = events(), hashes(host.vault)

    stub = host.stubs / "rsync"
    body = stub.read_text(encoding="utf-8").removeprefix("#!/bin/bash\n")
    swap = f"rm -rf '{host.state}'; mv '{saved}' '{host.state}'; cp '{other}'/* '{host.vault}/'"
    guard = f'case "$*" in *"/view/"*) if [ -d \'{saved}\' ]; then {swap}; fi ;; esac\n'
    stub.write_text(f"#!/bin/bash\n{guard}{body}", encoding="utf-8")
    result = host.run(CANDIDATE)
    assert result.returncode == 10, result.stdout + result.stderr
    assert not saved.exists() and hashes(host.vault) != chain

    calls = tmp_path / "calls.log"
    _log_remote_calls(host, calls)
    assert host.run(CANDIDATE).returncode == 10
    assert not calls.exists()
    put(a)
    for _ in range(2):
        assert "kept 8 events" in _ok(host)
        assert "/view/" in calls.read_text(encoding="utf-8")
        calls.unlink()

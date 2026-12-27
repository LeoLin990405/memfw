"""End-to-end runs of the sync script against a synthetic, offline host."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from memfw.core.models import Event, EventKind
from memfw.core.repository import Repository
from memfw.runtime.index import is_search_index_fresh
from tests.fleet_vault_sync_fixtures import (
    CANDIDATE,
    LEGACY,
    LEGACY_SHA256,
    ROOT,
    SOURCES,
    SyncHost,
    add_memory,
    append_access,
    hashes,
    search_ids,
)

pytestmark = pytest.mark.skipif(
    shutil.which("rsync") is None or not Path("/usr/bin/python3").exists(),
    reason="the sync script needs rsync and /usr/bin/python3",
)

VIEW = {f"m{number}": f"original body {number}" for number in range(12)}


@pytest.fixture
def host(tmp_path: Path) -> SyncHost:
    host = SyncHost(tmp_path)
    host.publish_view(VIEW)
    return host


def _ok(host: SyncHost, script: Path) -> None:
    result = host.run(script)
    assert result.returncode == 0, result.stdout + result.stderr


def test_legacy_fixture_is_pinned() -> None:
    assert hashlib.sha256(LEGACY.read_bytes()).hexdigest() == LEGACY_SHA256


SETTINGS = ("VENV", "VIEW_SRC", "CONCEPTS_SRC", "CAND_REMOTE", "NOTES_ENDPOINT")


@pytest.mark.parametrize("name", SETTINGS)
def test_missing_deployment_setting_stops_before_anything_is_touched(
    host: SyncHost, name: str
) -> None:
    result = host.run(CANDIDATE, **{f"FLEET_SYNC_{name}": ""})
    assert result.returncode == 2, result.stdout + result.stderr
    assert f"FAIL FLEET_SYNC_{name} is not set" in result.stdout
    assert not host.vault.exists() and not host.state.exists()


@pytest.mark.parametrize("script", [CANDIDATE, LEGACY], ids=["candidate", "legacy"])
def test_scripts_name_no_remote_host_or_fixed_port(script: Path) -> None:
    """The repository is public: a deployment is described by its settings only."""

    code = [
        line
        for line in script.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith("#")
    ]
    assert not [line for line in code if re.search(r"[\w.-]+:/(?!/)\w", line)]
    assert not [line for line in code if re.search(r"127\.0\.0\.1:\d", line)]


def test_negative_control_legacy_swap_resets_the_event_chain(host: SyncHost) -> None:
    """T01: the original fault. If this stops failing the way it did, T02 proves nothing."""

    _ok(host, LEGACY)
    committed = append_access(host.vault, 100)
    inode = host.vault.stat().st_ino
    _ok(host, LEGACY)

    assert host.vault.stat().st_ino != inode
    assert hashes(host.vault) == []  # valid, empty, and `log verify` clean
    assert hashes(host.data / "fleet-vault.prev") == committed
    _ok(host, LEGACY)
    assert hashes(host.data / "fleet-vault.prev") == []  # the only copy is gone


def test_two_syncs_keep_every_committed_event(host: SyncHost) -> None:
    """T02 and T03."""

    _ok(host, CANDIDATE)
    committed = append_access(host.vault, 100)
    inodes = (host.vault.stat().st_ino, (host.vault / ".memfw.lock").stat().st_ino)
    _ok(host, CANDIDATE)
    assert hashes(host.vault) == committed

    committed += append_access(host.vault, 3)
    _ok(host, CANDIDATE)
    assert hashes(host.vault) == committed
    assert len(committed) == 103
    assert inodes == (host.vault.stat().st_ino, (host.vault / ".memfw.lock").stat().st_ino)


def test_sync_really_publishes_adds_updates_and_deletes(host: SyncHost) -> None:
    """T09: a sync that skips its work must not pass as history preservation."""

    _ok(host, CANDIDATE)
    committed = append_access(host.vault, 5)
    changed = dict(VIEW)
    del changed["m1"]
    changed["m2"] = "replacement zebra body"
    changed["m99"] = "brand new walrus body"
    host.publish_view(changed)
    _ok(host, CANDIDATE)

    assert {path.stem for path in (host.vault / "memories").glob("*.md")} == set(changed)
    assert search_ids(host.vault, "zebra") == {"m2"}
    assert search_ids(host.vault, "walrus") == {"m99"}
    assert "m1" not in search_ids(host.vault, "original")
    assert "fleet_compat: true" in (host.vault / "vault.yaml").read_text(encoding="utf-8")
    assert hashes(host.vault) == committed


def test_candidates_dreams_and_okf_proposals_survive(host: SyncHost) -> None:
    """T10: forwarded once, local-only assets kept, authority removals mirrored."""

    _ok(host, CANDIDATE)
    local = host.vault / "_candidates"
    authority = host.authority / "_candidates"
    assert (local / "remember" / "from-authority.md").is_file()
    (local / "remember" / "mine.md").write_text("mine\n")
    (local / "proposals").mkdir(exist_ok=True)
    (local / "proposals" / "p.json").write_text("{}\n")
    (local / "dream" / "d1").mkdir(parents=True)
    (local / "dream" / "d1" / "dream.md").write_text("dream\n")
    (host.vault / "_okf_proposals").mkdir()
    (host.vault / "_okf_proposals" / "o.json").write_text("{}\n")
    _ok(host, CANDIDATE)

    assert (authority / "remember" / "mine.md").read_text() == "mine\n"
    assert (authority / "proposals-memfw" / "p.json").is_file()
    assert not (authority / "dream").exists()
    assert (local / "remember" / "mine.md").is_file()
    assert (local / "dream" / "d1" / "dream.md").read_text() == "dream\n"
    assert (host.vault / "_okf_proposals" / "o.json").is_file()

    # The authority consumed both: they leave the mirror and are not sent again.
    (authority / "remember" / "mine.md").unlink()
    (authority / "remember" / "from-authority.md").unlink()
    _ok(host, CANDIDATE)
    assert not (local / "remember" / "mine.md").exists()
    assert not (local / "remember" / "from-authority.md").exists()
    assert not (authority / "remember" / "mine.md").exists()


def test_failed_index_build_leaves_the_live_vault_alone(host: SyncHost) -> None:
    """T08: preparation fails before anything is published."""

    _ok(host, CANDIDATE)
    committed = append_access(host.vault, 4)
    before = {
        path.relative_to(host.vault): path.read_bytes()
        for path in host.vault.rglob("*")
        if path.is_file()
    }
    host.publish_view({**VIEW, "m50": "never published"})
    memfw = host.venv / "bin" / "memfw"
    memfw.write_text("#!/bin/bash\necho boom >&2\nexit 1\n", encoding="utf-8")
    result = host.run(CANDIDATE)

    assert result.returncode == 4, result.stdout + result.stderr
    after = {
        path.relative_to(host.vault): path.read_bytes()
        for path in host.vault.rglob("*")
        if path.is_file()
    }
    assert after == before
    assert hashes(host.vault) == committed


def test_sync_refuses_a_vault_whose_history_was_swapped(host: SyncHost) -> None:
    """The checkpoint of the last sync catches a reset made between two syncs."""

    _ok(host, CANDIDATE)
    append_access(host.vault, 6)
    _ok(host, CANDIDATE)
    for name in ("events.jsonl", "events.state.json"):
        shutil.copy2(host.view / name, host.vault / name)
    host.publish_view({**VIEW, "m50": "never published"})
    result = host.run(CANDIDATE)

    assert result.returncode == 10, result.stdout + result.stderr
    assert not (host.vault / "memories" / "m50.md").exists()


# -- transport failures --------------------------------------------------------

#: Every rsync/ssh call of the script: which stub, and what singles the call out.
TRANSPORT = {
    "view": ("rsync", "/view/"),
    "concepts": ("rsync", "/concepts/"),
    "mkdir": ("ssh", "mkdir"),
    "forward": ("rsync", "--files-from"),
    "mirror": ("rsync", "_candidates/ "),
}


def _fail_transport(host: SyncHost, call: str, code: int) -> None:
    tool, match = TRANSPORT[call]
    stub = host.stubs / tool
    body = stub.read_text(encoding="utf-8").removeprefix("#!/bin/bash\n")
    guard = f'case "$*" in *"{match}"*) exit {code} ;; esac\n'
    stub.write_text(f"#!/bin/bash\n{guard}{body}", encoding="utf-8")


@pytest.mark.parametrize("code", [10, 11, 12, 13])
@pytest.mark.parametrize("call", TRANSPORT)
def test_transport_exit_code_never_looks_like_a_publisher_code(
    host: SyncHost, call: str, code: int
) -> None:
    """rsync has its own 10..13; here those mean history, publish, lock, follow-up."""

    _ok(host, CANDIDATE)
    committed = append_access(host.vault, 2)
    (host.vault / "_candidates" / "remember" / "mine.md").write_text("mine\n")
    host.publish_view({**VIEW, "m50": "never published"})
    _fail_transport(host, call, code)
    result = host.run(CANDIDATE)

    assert result.returncode == 20, result.stdout + result.stderr
    failures = [line for line in result.stdout.splitlines() if " FAIL " in line]
    assert len(failures) == 1 and f"exit {code}" in failures[0], result.stdout
    assert not (host.vault / "memories" / "m50.md").exists()
    assert hashes(host.vault) == committed


# -- history anchors across an interrupted sync --------------------------------

_DIES_BEFORE_CHECKPOINT = """
import importlib.util, os, sys
spec = importlib.util.spec_from_file_location("publisher", {publisher!r})
publisher = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = publisher
spec.loader.exec_module(publisher)
write = publisher._write_json
def dying(path, value):
    if path.name == "checkpoint.json":
        os._exit(9)
    write(path, value)
publisher._write_json = dying
sys.exit(publisher.main())
"""


def _swap_in_an_empty_chain(host: SyncHost) -> None:
    for name in ("events.jsonl", "events.state.json"):
        shutil.copy2(host.view / name, host.vault / name)


def _count(path: Path) -> int:
    return int(json.loads(path.read_text(encoding="utf-8"))["event_count"])


@pytest.mark.parametrize("swapped", [True, False])
def test_kill_between_commit_and_checkpoint_keeps_the_history_anchor(
    host: SyncHost, tmp_path: Path, swapped: bool
) -> None:
    """The commit is recorded, the checkpoint is not, and then the chain is replaced."""

    _ok(host, CANDIDATE)
    committed = append_access(host.vault, 5)
    dying = tmp_path / "dying_publisher.py"
    publisher = str(ROOT / "scripts" / "fleet_vault_publish.py")
    dying.write_text(_DIES_BEFORE_CHECKPOINT.format(publisher=publisher), encoding="utf-8")
    assert host.run(CANDIDATE, FLEET_SYNC_PUBLISHER=str(dying)).returncode == 9
    journal = host.state / "journal.json"
    assert json.loads(journal.read_text(encoding="utf-8"))["phase"] == "committed"
    assert _count(host.state / "checkpoint.json") == 0  # the older, weaker anchor

    if not swapped:
        _ok(host, CANDIDATE)
        assert hashes(host.vault) == committed
        assert _count(host.state / "checkpoint.json") == 5
        assert not journal.exists()
        return
    _swap_in_an_empty_chain(host)
    host.publish_view({**VIEW, "m50": "never published"})
    for _ in range(2):  # refusing once must not use the evidence up
        result = host.run(CANDIDATE)
        assert result.returncode == 10, result.stdout + result.stderr
        assert " FAIL " in result.stdout
        assert not (host.vault / "memories" / "m50.md").exists()
        assert journal.exists()


def test_start_checkpoint_of_an_unfinished_sync_is_not_thrown_away(host: SyncHost) -> None:
    """A sync that died while pulling leaves the only anchor for the newest events."""

    _ok(host, CANDIDATE)
    start = host.state / "sync-start.json"
    assert not start.exists()  # used up by a sync that finished
    append_access(host.vault, 5)
    rsync = (host.stubs / "rsync").read_text(encoding="utf-8")
    _fail_transport(host, "view", 23)
    assert host.run(CANDIDATE).returncode != 0
    assert _count(start) == 5 and _count(host.state / "checkpoint.json") == 0

    (host.stubs / "rsync").write_text(rsync, encoding="utf-8")
    _swap_in_an_empty_chain(host)
    for _ in range(2):
        result = host.run(CANDIDATE)
        assert result.returncode == 10, result.stdout + result.stderr
        assert _count(start) == 5


_DIES_BEFORE_COMMIT = """
import importlib.util, os, sys
from pathlib import Path
from memfw.core.models import EventKind
from memfw.core.repository import Repository
spec = importlib.util.spec_from_file_location("publisher", {publisher!r})
publisher = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = publisher
spec.loader.exec_module(publisher)
if sys.argv[1] == "publish":  # two more events were committed during the pull
    for _ in range(2):
        Repository(Path(sys.argv[2])).capture_event(
            EventKind.MEMORY_ACCESS,
            actor="mechanism",
            details={{"memory_id": "m0", "operation": "fts_retrieve"}},
        )
write = publisher._write_json
def dying(path, value):
    if value.get("phase") == "committed":
        os._exit(9)
    write(path, value)
publisher._write_json = dying
sys.exit(publisher.main())
"""


def _events(root: Path) -> dict[str, bytes]:
    return {name: (root / name).read_bytes() for name in ("events.jsonl", "events.state.json")}


def _put_events(root: Path, events: dict[str, bytes]) -> None:
    for name, data in events.items():
        (root / name).write_bytes(data)


def _record_remote_calls(host: SyncHost, log: Path) -> None:
    """Make both transport stubs write down each call before they do anything."""

    for tool in ("rsync", "ssh"):
        stub = host.stubs / tool
        body = stub.read_text(encoding="utf-8").removeprefix("#!/bin/bash\n")
        stub.write_text(f"#!/bin/bash\necho \"{tool} $*\" >> '{log}'\n{body}", encoding="utf-8")


def test_events_committed_during_a_killed_sync_are_not_forgotten(
    host: SyncHost, tmp_path: Path
) -> None:
    """START knows 5 events and only the journal knows 7. Back at 5 is a loss."""

    _ok(host, CANDIDATE)
    append_access(host.vault, 5)
    five = _events(host.vault)
    dying = tmp_path / "dying_publisher.py"
    publisher = str(ROOT / "scripts" / "fleet_vault_publish.py")
    dying.write_text(_DIES_BEFORE_COMMIT.format(publisher=publisher), encoding="utf-8")
    assert host.run(CANDIDATE, FLEET_SYNC_PUBLISHER=str(dying)).returncode == 9
    journal = json.loads((host.state / "journal.json").read_text(encoding="utf-8"))
    assert (journal["phase"], journal["kept"]["event_count"]) == ("publishing", 7)
    assert _count(host.state / "sync-start.json") == 5
    seven, committed = _events(host.vault), hashes(host.vault)

    _put_events(host.vault, five)
    records = {path.name: path.read_bytes() for path in host.state.glob("*.json")}
    calls = tmp_path / "calls.log"
    _record_remote_calls(host, calls)
    for _ in range(2):
        result = host.run(CANDIDATE)
        assert result.returncode == 10, result.stdout + result.stderr
        assert not calls.exists(), calls.read_text()
        assert {path.name: path.read_bytes() for path in host.state.glob("*.json")} == records
    _put_events(host.vault, seven)
    _ok(host, CANDIDATE)
    assert hashes(host.vault) == committed
    assert _count(host.state / "checkpoint.json") == 7


@pytest.mark.parametrize("count", [2, 3, 4], ids=["short", "same", "longer"])
def test_forked_chain_stops_before_any_remote_call(
    host: SyncHost, tmp_path: Path, count: int
) -> None:
    """No candidate leaves the machine and the fork does not become the baseline."""

    _ok(host, CANDIDATE)
    committed = append_access(host.vault, 3)
    _ok(host, CANDIDATE)
    good = _events(host.vault)
    records = {path.name: path.read_bytes() for path in host.state.glob("*.json")}
    assert "sync-start.json" not in records
    _swap_in_an_empty_chain(host)
    append_access(host.vault, count)
    (host.vault / "_candidates" / "remember" / "local.md").write_text("local\n")
    calls = tmp_path / "calls.log"
    _record_remote_calls(host, calls)

    for _ in range(2):
        result = host.run(CANDIDATE)
        assert result.returncode == 10, result.stdout + result.stderr
        assert not calls.exists(), calls.read_text()
        assert {path.name: path.read_bytes() for path in host.state.glob("*.json")} == records
    assert not (host.authority / "_candidates" / "remember" / "local.md").exists()

    _put_events(host.vault, good)
    _ok(host, CANDIDATE)
    assert "rsync" in calls.read_text() and "ssh" in calls.read_text()  # the log does work
    assert (host.authority / "_candidates" / "remember" / "local.md").is_file()
    assert hashes(host.vault) == committed


_LOADS_PUBLISHER = """
import importlib.util, os, sys
from pathlib import Path
from tests.fleet_vault_sync_fixtures import append_access
spec = importlib.util.spec_from_file_location("publisher", {publisher!r})
publisher = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = publisher
spec.loader.exec_module(publisher)
"""

_CANNOT_STAT_START = """
def failing(real):
    def call(target, *args, **kwargs):
        if str(target).endswith("/sync-start.json"):
            raise OSError(5, "Input/output error", str(target))
        return real(target, *args, **kwargs)
    return call
os.stat, os.lstat = failing(os.stat), failing(os.lstat)
sys.exit(publisher.main())
"""

_LOSES_EVENTS = """
if sys.argv[1] != "publish":
    sys.exit(publisher.main())
root = Path(sys.argv[2])
names = ("events.jsonl", "events.state.json")
five = {{name: (root / name).read_bytes() for name in names}}
append_access(root, 2)  # committed during the pull: START does not know them
for name in names:
    Path({saved!r}, name).write_bytes((root / name).read_bytes())
def swap():
    for name, data in five.items():
        (root / name).write_bytes(data)
real = publisher.publish
def publish(*args, **kwargs):
    return real(*args, on_step=lambda step: swap() if step == {step!r} else None, **kwargs)
publisher.publish = publish
status = publisher.main()
if {step!r} == "returned":  # the publish is over and its lock is free
    assert status == 0
    swap()
sys.exit(status)
"""


def _publisher(path: Path, body: str, **values: str) -> dict[str, str]:
    """A publisher with a fault in it, as the settings of a run."""

    source = str(ROOT / "scripts" / "fleet_vault_publish.py")
    path.write_text((_LOADS_PUBLISHER + body).format(publisher=source, **values), encoding="utf-8")
    sources = os.pathsep.join(map(str, (ROOT, *SOURCES)))
    return {"FLEET_SYNC_PUBLISHER": str(path), "PYTHONPATH": sources}


def test_unreadable_start_record_stops_before_any_remote_call(
    host: SyncHost, tmp_path: Path
) -> None:
    """An I/O error on the strongest record must not turn 5 of 7 events into the baseline."""

    _ok(host, CANDIDATE)
    append_access(host.vault, 5)
    _ok(host, CANDIDATE)
    five = _events(host.vault)
    append_access(host.vault, 2)
    rsync = (host.stubs / "rsync").read_text(encoding="utf-8")
    _fail_transport(host, "view", 23)
    assert host.run(CANDIDATE).returncode == 20
    (host.stubs / "rsync").write_text(rsync, encoding="utf-8")
    records = {path.name: path.read_bytes() for path in host.state.glob("*.json")}
    assert _count(host.state / "sync-start.json") == 7
    assert _count(host.state / "checkpoint.json") == 5
    _put_events(host.vault, five)
    (host.vault / "_candidates" / "remember" / "local.md").write_text("local\n")
    calls = tmp_path / "calls.log"
    _record_remote_calls(host, calls)

    for extra in (_publisher(tmp_path / "eio.py", _CANNOT_STAT_START), {}):
        result = host.run(CANDIDATE, **extra)
        assert result.returncode == 10, result.stdout + result.stderr
        assert not calls.exists(), calls.read_text()
        assert {path.name: path.read_bytes() for path in host.state.glob("*.json")} == records
    assert not (host.authority / "_candidates" / "remember" / "local.md").exists()


@pytest.mark.parametrize("step", ["committed", "returned"])
def test_events_lost_after_the_commit_fail_the_same_run(
    host: SyncHost, tmp_path: Path, step: str
) -> None:
    """START knows 5 events, the publish saw 7. Ending with 5 is not "kept 7 events"."""

    _ok(host, CANDIDATE)
    append_access(host.vault, 5)
    saved = tmp_path / "seven"
    saved.mkdir()
    extra = _publisher(tmp_path / "losing.py", _LOSES_EVENTS, step=step, saved=str(saved))
    result = host.run(CANDIDATE, **extra)
    assert len(hashes(host.vault)) == 5
    assert result.returncode == 10, result.stdout + result.stderr
    assert " FAIL " in result.stdout and " ok " not in result.stdout
    assert "kept 7" not in result.stdout

    calls = tmp_path / "calls.log"
    _record_remote_calls(host, calls)
    result = host.run(CANDIDATE)
    assert result.returncode == 10, result.stdout + result.stderr
    assert not calls.exists(), calls.read_text()

    _put_events(host.vault, _events(saved))
    _ok(host, CANDIDATE)
    assert len(hashes(host.vault)) == 7
    assert _count(host.state / "checkpoint.json") == 7


_WEAKENS_THE_CHECKPOINT = """
root = Path(sys.argv[2])
state = root.parent / "fleet-vault-sync-state"
if sys.argv[1] == "publish":
    names = ("events.jsonl", "events.state.json")
    five = {{name: (root / name).read_bytes() for name in names}}
    append_access(root, 2)
    status = publisher.main()
    assert status == 0
    for name, data in five.items():
        (root / name).write_bytes(data)
    sys.exit(status)
if sys.argv[1] == "finish":
    (state / "checkpoint.json").write_bytes((state / "sync-start.json").read_bytes())
sys.exit(publisher.main())
"""


def test_success_line_reports_the_count_that_was_checked_last(
    host: SyncHost, tmp_path: Path
) -> None:
    """The publish saw 7 events, the last check only 5. No count makes that a success."""

    _ok(host, CANDIDATE)
    append_access(host.vault, 5)
    result = host.run(CANDIDATE, **_publisher(tmp_path / "weak.py", _WEAKENS_THE_CHECKPOINT))
    assert result.returncode == 10, result.stdout + result.stderr
    assert "FAIL history check after publish" in result.stdout
    assert " ok " not in result.stdout and "kept" not in result.stdout
    assert len(hashes(host.vault)) == 5
    assert _count(host.state / "sync-start.json") == 5

    # Both files on disk say 5 now. The next run must still know that there were 7.
    calls = tmp_path / "calls.log"
    _record_remote_calls(host, calls)
    result = host.run(CANDIDATE)
    assert result.returncode == 10, result.stdout + result.stderr
    assert not calls.exists(), calls.read_text()


_ONLY_THE_CHECKPOINT_IS_OLD = """
if sys.argv[1] == "finish":
    state = Path(sys.argv[2]).parent / "fleet-vault-sync-state"
    (state / "checkpoint.json").write_bytes(Path({old!r}).read_bytes())
sys.exit(publisher.main())
"""


def test_checkpoint_weaker_than_the_start_does_not_use_the_start_up(
    host: SyncHost, tmp_path: Path
) -> None:
    """The chain still has all 5 events, but only START would notice if it fell back to 3."""

    _ok(host, CANDIDATE)
    append_access(host.vault, 3)
    _ok(host, CANDIDATE)
    three, old = _events(host.vault), tmp_path / "old.json"
    shutil.copy2(host.state / "checkpoint.json", old)
    committed = append_access(host.vault, 2)
    extra = _publisher(tmp_path / "old.py", _ONLY_THE_CHECKPOINT_IS_OLD, old=str(old))
    result = host.run(CANDIDATE, **extra)
    assert result.returncode == 10, result.stdout + result.stderr
    assert " FAIL " in result.stdout and " ok " not in result.stdout
    assert _count(host.state / "checkpoint.json") == 3
    assert _count(host.state / "sync-start.json") == 5

    five = _events(host.vault)
    _put_events(host.vault, three)
    assert host.run(CANDIDATE, "--require-nonzero").returncode == 10
    _put_events(host.vault, five)
    _ok(host, CANDIDATE)
    assert hashes(host.vault)[-2:] == committed
    assert {path.name for path in host.state.glob("*.json")} == {
        "authority-candidates.json",
        "checkpoint.json",
    }


_HISTORY_FALLS_BACK = """
command, fault = sys.argv[1], {fault!r}
root, saved = Path(sys.argv[2]), Path({saved!r})
state = root.parent / "fleet-vault-sync-state"
weak = (saved / "weak.json").read_text()
def put(count):
    for name in ("events.jsonl", "events.state.json"):
        (root / name).write_bytes((saved / count / name).read_bytes())
if command == "start" and fault == "start-replaced":
    status = publisher.main()
    (state / "sync-start.json").write_text(weak)
    put("five")
    sys.exit(status)
if command == "finish" and fault == "tail-appended":
    append_access(root, 3)
if command == "finish" and fault.startswith("receipt"):
    # published.json is what an earlier run left: the only record of events 6 and 7
    (state / "published.json").write_bytes((state / "checkpoint.json").read_bytes())
    (state / "sync-start.json").write_text(weak)
    (state / "checkpoint.json").write_text(weak)
    if fault == "receipt-overwritten":
        (state / "checkpoint.json").unlink()
    sys.argv = [weak if argument.startswith("{{") else argument for argument in sys.argv]
sys.exit(publisher.main())
"""


@pytest.mark.parametrize(
    "fault", ["start-replaced", "tail-appended", "receipt-ignored", "receipt-overwritten"]
)
def test_history_that_was_seen_once_cannot_fall_back_unnoticed(
    host: SyncHost, tmp_path: Path, fault: str
) -> None:
    """Whatever a run has read of the chain, that run or the next one must miss it.

    checkpoint.json knows 5 events and the run starts with 7. ``start-replaced``: the
    START file and the chain go back to 5 as soon as START is written. ``tail-appended``: 3 more
    events arrive after the publish, and only the last check reads them. ``receipt-*``:
    published.json knows 7, everything the last check is given knows 5.
    """

    _ok(host, CANDIDATE)
    append_access(host.vault, 5)
    _ok(host, CANDIDATE)
    five = _events(host.vault)
    saved = tmp_path / "saved"
    (saved / "five").mkdir(parents=True)
    _put_events(saved / "five", five)
    shutil.copy2(host.state / "checkpoint.json", saved / "weak.json")
    append_access(host.vault, 2)
    seven = _events(host.vault)
    extra = _publisher(tmp_path / "falling.py", _HISTORY_FALLS_BACK, fault=fault, saved=str(saved))
    result = host.run(CANDIDATE, **extra)

    whole, short = seven, five
    if fault == "tail-appended":
        assert result.returncode == 0, result.stdout + result.stderr
        assert "kept 10 events" in result.stdout
        assert _count(host.state / "checkpoint.json") == 10
        whole, short = _events(host.vault), seven
    else:
        assert result.returncode == 10, result.stdout + result.stderr
        assert "history" in _only_failure(result.stdout) or fault == "start-replaced"
        assert " ok " not in result.stdout and "kept" not in result.stdout
        if fault.startswith("receipt"):
            assert _count(host.state / "published.json") == 7

    _put_events(host.vault, short)
    calls = tmp_path / "calls.log"
    _record_remote_calls(host, calls)
    for _ in range(2):  # refusing once must not use the evidence up
        result = host.run(CANDIDATE)
        assert result.returncode == 10, result.stdout + result.stderr
        assert not calls.exists(), calls.read_text()
    _put_events(host.vault, whole)
    _ok(host, CANDIDATE)
    assert _count(host.state / "checkpoint.json") == len(hashes(host.vault))
    assert {path.name for path in host.state.glob("*.json")} == {
        "authority-candidates.json",
        "checkpoint.json",
    }


def test_linked_vault_root_stops_before_any_remote_call(host: SyncHost, tmp_path: Path) -> None:
    _ok(host, CANDIDATE)
    host.vault.rename(tmp_path / "moved-away")
    host.vault.symlink_to(tmp_path / "moved-away")
    calls = tmp_path / "calls.log"
    _record_remote_calls(host, calls)
    result = host.run(CANDIDATE)
    assert result.returncode == 11, result.stdout + result.stderr
    assert not calls.exists(), calls.read_text()


def test_vanished_vault_stops_before_any_remote_call(host: SyncHost, tmp_path: Path) -> None:
    _ok(host, CANDIDATE)
    append_access(host.vault, 3)
    _ok(host, CANDIDATE)
    shutil.rmtree(host.vault)
    calls = tmp_path / "calls.log"
    _record_remote_calls(host, calls)
    result = host.run(CANDIDATE)
    assert result.returncode == 10, result.stdout + result.stderr
    assert not calls.exists() and not host.vault.exists()


# -- local failures ------------------------------------------------------------


def _stub_failing(host: SyncHost, tool: str, match: str) -> None:
    real = shutil.which(tool, path="/bin:/usr/bin")
    host._script(
        host.stubs / tool,
        f'#!/bin/bash\ncase "$*" in *"{match}"*) echo "{tool}: boom" >&2; exit 1 ;; esac\n'
        f'exec {real} "$@"\n',
    )


_LEDGER_FAULT = """
if sys.argv[1] == "ledger" and sys.argv[3] == {command!r}:
    write = publisher._write_file
    def full(path, data):
        raise OSError(28, "No space left on device", str(path))
    publisher._write_file = full
sys.exit(publisher.main())
"""


def _ledger_path(host: SyncHost) -> Path:
    return host.data / "fleet-vault-forwarded.txt"


def _only_failure(stdout: str) -> str:
    failures = [line for line in stdout.splitlines() if " FAIL " in line]
    assert len(failures) == 1, stdout
    return failures[0]


@pytest.mark.parametrize("command", ["begin", "record"])
def test_ledger_that_cannot_be_written_stops_the_sync(
    host: SyncHost, tmp_path: Path, command: str
) -> None:
    """Unrecorded, an authority candidate would be forwarded back once it was consumed."""

    _ok(host, CANDIDATE)
    committed = append_access(host.vault, 2)
    remember = host.authority / "_candidates" / "remember"
    (remember / "second.md").write_text("second\n")
    if command == "begin":
        (host.vault / "_candidates" / "remember" / "mine.md").write_text("mine\n")
    host.publish_view({**VIEW, "m50": "never published"})
    recorded = _ledger_path(host).read_bytes()
    calls = tmp_path / "calls.log"
    _record_remote_calls(host, calls)
    extra = _publisher(tmp_path / "full.py", _LEDGER_FAULT, command=command)
    result = host.run(CANDIDATE, **extra)
    assert result.returncode == 6, result.stdout + result.stderr
    assert "ledger" in _only_failure(result.stdout)
    assert _ledger_path(host).read_bytes() == recorded
    assert "--files-from" not in calls.read_text()  # nothing is sent without a pending record
    assert not (remember / "mine.md").exists()
    assert not (host.vault / "_candidates" / "remember" / "second.md").exists()
    assert not (host.vault / "memories" / "m50.md").exists()

    _ok(host, CANDIDATE)
    assert "remember/second.md" in _ledger_path(host).read_text().splitlines()
    assert (remember / "mine.md").exists() == (command == "begin")
    (remember / "second.md").unlink()  # consumed
    _ok(host, CANDIDATE)
    assert not (remember / "second.md").exists()
    assert hashes(host.vault) == committed


def test_partial_ledger_record_is_refused_until_it_is_repaired(host: SyncHost) -> None:
    """Appending to half a record loses the next one, and that candidate comes back."""

    _ok(host, CANDIDATE)
    ledger, remember = _ledger_path(host), host.authority / "_candidates" / "remember"
    good = ledger.read_bytes()
    ledger.write_bytes(good + b"remember/part")
    (remember / "x.md").write_text("remote\n")
    host.publish_view({**VIEW, "m50": "new"})
    for _ in range(2):
        result = host.run(CANDIDATE)
        assert result.returncode == 6, result.stdout + result.stderr
        assert "ledger" in _only_failure(result.stdout)
        assert ledger.read_bytes() == good + b"remember/part"
        assert not (host.vault / "_candidates" / "remember" / "x.md").exists()
        assert not (host.vault / "memories" / "m50.md").exists()

    ledger.write_bytes(good)  # the documented repair: drop the incomplete last line
    _ok(host, CANDIDATE)
    assert ledger.read_text().splitlines() == ["remember/from-authority.md", "remember/x.md"]
    (remember / "x.md").unlink()  # consumed
    result = host.run(CANDIDATE)
    assert result.returncode == 0 and " forwarded 1 " not in result.stdout, result.stdout
    assert not (remember / "x.md").exists()


#: (local directory, authority directory, file name) of the two kinds of candidate.
KINDS = [("remember", "remember", "x.md"), ("proposals", "proposals-memfw", "x.json")]


@pytest.mark.parametrize("consumed", [True, False], ids=["consumed", "waiting"])
@pytest.mark.parametrize(("local", "remote", "name"), KINDS, ids=["remember", "proposals"])
def test_forwarded_but_unrecorded_candidate_is_not_sent_twice(
    host: SyncHost, tmp_path: Path, local: str, remote: str, name: str, consumed: bool
) -> None:
    """The candidate arrived, then the disk was full. The authority may use it before the retry."""

    _ok(host, CANDIDATE)
    mine = host.vault / "_candidates" / local / name
    mine.parent.mkdir(exist_ok=True)
    mine.write_text("mine\n")
    theirs = host.authority / "_candidates" / remote / name
    result = host.run(CANDIDATE, **_publisher(tmp_path / "full.py", _LEDGER_FAULT, command="sent"))
    assert result.returncode == 6, result.stdout + result.stderr
    assert "sent" in _only_failure(result.stdout)
    assert theirs.is_file()
    assert f"pending {local}/{name}" in _ledger_path(host).read_text().splitlines()

    if consumed:
        theirs.unlink()
    for _ in range(2):
        result = host.run(CANDIDATE)
        assert result.returncode == (21 if consumed else 0), result.stdout + result.stderr
        assert " forwarded 1 " not in result.stdout
        assert theirs.exists() != consumed
        # A proposal lives in another directory there, so the mirror drops it once it is settled.
        assert mine.exists() == (consumed or local == "remember")
        # Seen at the authority, it is settled. Not seen, only a person can tell.
        assert (f"WARN not sent again: {local}/{name}" in result.stdout) == consumed
        lines = _ledger_path(host).read_text().splitlines()
        assert (f"pending {local}/{name}" if consumed else f"{local}/{name}") in lines


@pytest.mark.parametrize("arrived", [True, False])
def test_failed_forwarding_is_settled_by_what_the_authority_has(
    host: SyncHost, arrived: bool
) -> None:
    """rsync can fail before or after the file is there; its status does not tell which."""

    _ok(host, CANDIDATE)
    mine = host.vault / "_candidates" / "remember" / "x.md"
    mine.write_text("mine\n")
    theirs = host.authority / "_candidates" / "remember" / "x.md"
    stub = host.stubs / "rsync"
    working = stub.read_text(encoding="utf-8")
    if arrived:
        failing = working.replace('exec "$REAL_RSYNC" "${args[@]}"', '"$REAL_RSYNC" "${args[@]}"')
        failing += 'rc=$?; case "${args[*]}" in *--files-from*) exit 12 ;; esac; exit $rc\n'
        stub.write_text(failing, encoding="utf-8")
    else:
        _fail_transport(host, "forward", 12)
    assert host.run(CANDIDATE).returncode == 20
    assert theirs.exists() == arrived
    assert "pending remember/x.md" in _ledger_path(host).read_text().splitlines()
    stub.write_text(working, encoding="utf-8")

    committed = append_access(host.vault, 2)
    for number in range(2):
        host.publish_view({**VIEW, f"m5{number}": "published"})
        result = host.run(CANDIDATE)
        assert result.returncode == (0 if arrived else 21), result.stdout + result.stderr
        assert " forwarded 1 " not in result.stdout and theirs.exists() == arrived
        assert ("WARN not sent again: remember/x.md" in result.stdout) != arrived
        assert (" ok " in result.stdout) == arrived
        if not arrived:  # everything else was done, and the line says so
            failure = _only_failure(result.stdout)
            assert "1 candidate" in failure and "kept 2 events" in failure
        assert (host.vault / "memories" / f"m5{number}.md").is_file()
        assert hashes(host.vault) == committed
        assert mine.is_file()
    if not arrived:  # the documented decision: it never arrived, so drop the line
        ledger = _ledger_path(host)
        ledger.write_text(ledger.read_text().replace("pending remember/x.md\n", ""))
        _ok(host, CANDIDATE)
        assert theirs.read_text() == "mine\n"


def test_authority_without_candidates_is_not_a_ledger_failure(host: SyncHost) -> None:
    shutil.rmtree(host.authority / "_candidates" / "remember")
    _ok(host, CANDIDATE)
    (host.authority / "_candidates" / "remember").mkdir()
    _ok(host, CANDIDATE)


@pytest.mark.parametrize(
    ("fault", "code", "message"),
    [
        ("no-view-config", 6, "the pulled view has no vault.yaml"),
        ("no-memories", 3, "empty mirror"),
        ("bad-setting", 6, "FLEET_SYNC_CJK_SCORING must be off or bm25"),
        ("no-conversation-config", 6, "No such file or directory"),
        ("copy", 6, "staging of the current content"),
        ("no-python", 2, "FLEET_SYNC_VENV has no bin/python"),
        ("no-publisher", 2, "there is no publisher"),
    ],
)
def test_local_failure_has_its_own_status_and_one_fail_line(
    host: SyncHost, fault: str, code: int, message: str
) -> None:
    _ok(host, CANDIDATE)
    committed = append_access(host.vault, 2)
    host.publish_view({**VIEW, "m50": "never published"})
    extra: dict[str, str] = {}
    if fault == "no-view-config":
        (host.view / "vault.yaml").unlink()
    elif fault == "no-memories":
        shutil.rmtree(host.view / "memories")
    elif fault == "bad-setting":
        extra["FLEET_SYNC_CJK_SCORING"] = "bad"
    elif fault == "no-conversation-config":
        (host.data / "vault" / "vault.yaml").unlink()
    elif fault == "copy":
        _stub_failing(host, "cp", "/memories")
    elif fault == "no-python":
        extra["FLEET_SYNC_VENV"] = str(host.home / "nowhere")
    else:
        extra["FLEET_SYNC_PUBLISHER"] = str(host.home / "nowhere.py")
    result = host.run(CANDIDATE, **extra)

    assert result.returncode == code, result.stdout + result.stderr
    failures = [line for line in result.stdout.splitlines() if " FAIL " in line]
    assert len(failures) == 1 and message in failures[0], result.stdout
    if fault == "copy":
        assert "cp: boom" in result.stderr  # the original error is not swallowed
    assert not (host.vault / "memories" / "m50.md").exists()
    assert hashes(host.vault) == committed


@pytest.mark.parametrize(
    ("fault", "code"),
    [
        ("ls", 5),  # nothing depends on ls any more, so the guard itself refuses
        pytest.param(
            "unreadable",
            6,
            marks=pytest.mark.skipif(os.geteuid() == 0, reason="root reads every directory"),
        ),
        ("not-a-directory", 6),
    ],
)
def test_uncounted_memories_do_not_switch_the_shrink_guard_off(
    host: SyncHost, fault: str, code: int
) -> None:
    """12 memories may not become 1 because the 12 could not be counted."""

    _ok(host, CANDIDATE)
    committed = append_access(host.vault, 2)
    host.publish_view({"m0": "never published"})
    live = host.vault / "memories"
    if fault == "ls":
        _stub_failing(host, "ls", "/fleet-vault/memories")
    else:  # after the staging copy, so that the count is the first to notice
        change = f"chmod 300 '{live}'"
        if fault == "not-a-directory":
            change = f"mv '{live}' '{live}.away'; ln -s '{live}.nowhere' '{live}'"
        stub = host.stubs / "rsync"
        body = stub.read_text(encoding="utf-8").removeprefix("#!/bin/bash\n")
        guard = f'case "$*" in *"/concepts/"*) {change} ;; esac\n'
        stub.write_text(f"#!/bin/bash\n{guard}{body}", encoding="utf-8")
    result = host.run(CANDIDATE)
    if fault == "unreadable" and live.exists():
        live.chmod(0o700)

    assert result.returncode == code, result.stdout + result.stderr
    failures = [line for line in result.stdout.splitlines() if " FAIL " in line]
    assert len(failures) == 1 and " ok " not in result.stdout, result.stdout
    if fault == "not-a-directory":
        assert live.is_symlink()
        live = live.with_name("memories.away")
    else:
        assert "12 -> 1" in failures[0] or code == 6
    assert {path.stem for path in live.glob("*.md")} == set(VIEW)
    assert hashes(host.vault) == committed


def test_failure_after_the_publish_does_not_claim_nothing_was_published(host: SyncHost) -> None:
    _ok(host, CANDIDATE)
    append_access(host.vault, 2)
    host.publish_view({**VIEW, "m50": "published"})
    staging = host.data / "fleet-vault.next"
    host._script(  # the staging directory exists only at the end; the same call before is harmless
        host.stubs / "rm",
        f"#!/bin/bash\ncase \"$*\" in *'{staging}') [ ! -d '{staging}' ] || exit 1 ;; esac\n"
        'exec /bin/rm "$@"\n',
    )
    result = host.run(CANDIDATE)
    assert result.returncode == 13, result.stdout + result.stderr
    assert "FAIL local step: cleanup after the publish" in result.stdout
    assert (host.vault / "memories" / "m50.md").is_file()


def test_every_exit_status_of_the_script_is_documented() -> None:
    script = CANDIDATE.read_text(encoding="utf-8")
    table = (ROOT / "docs" / "fleet-vault-sync.md").read_text(encoding="utf-8")
    documented = {
        int(code) for row in re.findall(r"(?m)^\| ([\d, ]+) \|", table) for code in row.split(",")
    }
    used = {int(code) for code in re.findall(r"\b(?:fail|unhandled=)\s*(\d+)", script)}
    assert {2, 3, 4, 5, 6, 13, 20, 21} <= used
    assert used | {0, 10, 11, 12} == documented


# -- a CREATE on record, before and after a sync --------------------------------
#
# The publisher proves that no event was lost. It replaces ``memories/`` whole and never
# reads the chain's last word on a memory (``Repository.replay()``) against the files it
# publishes. The two cases below show both sides of that line. The result is not looked at
# with ``memfw fsck``: for a file that is missing it appends EXTERNAL_DELETE.

CREATED = "created-local"
BODY = "committed locally, before the authority had the memory quokka"
#: What ``create-missing`` pins: the ruling that the mirror boundary is accepted.
RULING = "mirror boundary accepted"
BOUNDARY = (
    "The event chain is kept, but the content can be replaced wholesale by the authority's "
    "view; the terminal projection of a CREATE is not verified."
)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _publisher_checkpoint_is(host: SyncHost, chain: list[str]) -> bool:
    """Whether ``checkpoint.json``, the chain the publisher recorded, is exactly ``chain``.

    The digest is derived here again, not by the code under test.
    """

    recorded: object = json.loads((host.state / "checkpoint.json").read_text(encoding="utf-8"))
    return recorded == {
        "event_count": len(chain),
        "last_hash": chain[-1],
        "digest": hashlib.sha256("\n".join(chain).encode("ascii")).hexdigest(),
    }


def _create_locally(host: SyncHost) -> Event:
    """A real CREATE in the live vault, then two accesses, so that it is not the head."""

    add_memory(host.vault, CREATED, BODY)
    append_access(host.vault, 2, memory_id=CREATED)
    events = Repository(host.vault).events()
    assert [event.kind for event in events] == [
        EventKind.CREATE,
        EventKind.MEMORY_ACCESS,
        EventKind.MEMORY_ACCESS,
    ]
    return events[0]


def _sync_over_a_local_create(
    host: SyncHost, *, view_has_it: bool
) -> tuple[CompletedProcess[str], Event, dict[str, object]]:
    """An acceptance run over a vault with a CREATE on record; the view has it or not.

    The view also has one new memory, so that the publish is seen to have happened. What
    the vault says afterwards is read by memfw itself, not by the code under test.
    """

    _ok(host, CANDIDATE)
    identity = (host.vault.stat().st_ino, (host.vault / ".memfw.lock").stat().st_ino)
    created = _create_locally(host)
    committed = hashes(host.vault)
    index_fresh_before = is_search_index_fresh(Repository(host.vault))
    live = host.vault / "memories" / f"{CREATED}.md"
    host.publish_view(
        {**VIEW, "m99": "brand new walrus body"},
        copies={CREATED: live} if view_has_it else None,
    )
    result = host.run(CANDIDATE, "--require-nonzero")

    chain, repository = hashes(host.vault), Repository(host.vault)
    served = host.view / "memories" / f"{CREATED}.md"
    pulled = (
        live.is_file()
        and served.is_file()
        and int(live.stat().st_mtime) == int(served.stat().st_mtime)
    )
    evidence: dict[str, object] = {
        "case": "create-present" if view_has_it else "create-missing",
        "memory_id": CREATED,
        "create_event_hash": created.event_hash,
        "create_after_hash": created.after_hash,
        "exit_code": result.returncode,
        "events_before": len(committed),
        "events_after": len(chain),
        "chain_prefix_kept": chain[: len(committed)] == committed,
        "checkpoint_is_chain": _publisher_checkpoint_is(host, chain),
        "root_and_lock_inodes_kept": identity
        == (host.vault.stat().st_ino, (host.vault / ".memfw.lock").stat().st_ino),
        "file_present": live.is_file(),
        "file_sha256": _sha256(live) if live.is_file() else None,
        "file_pulled_from_view": pulled,
        "replay_hash": repository.replay()[CREATED],
        "index_fresh_before": index_fresh_before,
        "index_fresh": is_search_index_fresh(repository),
        "search_hits": sorted(search_ids(host.vault, "quokka")),
        "walrus_published": "m99" in search_ids(host.vault, "walrus"),
    }
    if not view_has_it:
        evidence.update(ruling=RULING, risk=BOUNDARY)
    return result, created, evidence


def _record(tmp_path: Path, evidence: dict[str, object]) -> None:
    """Keep the evidence of one case: a file, and one line of the test's output.

    Where the latency gate keeps its measurements: with ``MEMFW_CREATE_PROJECTION_RECORD``
    set, the file is ``<that stem>-<case>.json`` next to that path, otherwise
    ``<case>.json`` in the test's own directory. A passing test's ``print`` is captured
    by pytest, so the file is where the evidence of a passing case is read from.
    """

    configured = os.environ.get("MEMFW_CREATE_PROJECTION_RECORD")
    if configured:
        stem = Path(configured)
        target = stem.with_name(f"{stem.stem}-{evidence['case']}{stem.suffix or '.json'}")
    else:
        target = tmp_path / f"{evidence['case']}.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(evidence, ensure_ascii=False, indent=1, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    print(f"EVIDENCE {json.dumps(evidence, sort_keys=True)}")


def test_create_present_keeps_the_event_and_the_file_in_agreement(
    host: SyncHost, tmp_path: Path
) -> None:
    """The view carries the memory exactly as its CREATE has it on record.

    After a run with ``--require-nonzero``: the chain before is the chain after, the
    CREATE included; the file is there and its SHA-256 is the hash the CREATE recorded,
    which is also what ``replay()`` gives; the new index finds it. So here what the kept
    chain says about the memory is true of the vault. The file is the one the pull
    brought (``file_pulled_from_view``), not the copy the sync stages from the vault.
    """

    result, created, evidence = _sync_over_a_local_create(host, view_has_it=True)
    _record(tmp_path, evidence)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "memories=14 (was 13)" in result.stdout and "kept 3 events" in result.stdout
    assert evidence == {
        "case": "create-present",
        "memory_id": CREATED,
        "create_event_hash": created.event_hash,
        "create_after_hash": created.after_hash,
        "exit_code": 0,
        "events_before": 3,
        "events_after": 3,
        "chain_prefix_kept": True,
        "checkpoint_is_chain": True,
        "root_and_lock_inodes_kept": True,
        "file_present": True,
        "file_sha256": created.after_hash,
        "file_pulled_from_view": True,
        "replay_hash": created.after_hash,
        "index_fresh_before": False,
        "index_fresh": True,
        "search_hits": [CREATED],
        "walrus_published": True,
    }, json.dumps(evidence, indent=2, sort_keys=True)


def test_create_missing_from_the_view_deletes_the_file_and_keeps_the_event(
    host: SyncHost, tmp_path: Path
) -> None:
    """The view does not carry the memory. Accepted boundary: the mirror wins.

    The sync passes as an acceptance run: exit 0 with ``--require-nonzero``, the chain
    with the CREATE is the chain after, the index is fresh, and its line looks like any
    other (13 memories before and after: the new one took the place of this one). What
    that does not show, and this pins: the file is gone, while the chain's last word on
    the memory is still its CREATE with the hash of the file that was there.

    A publisher that refused this, or that appended a deletion, changes this case. That
    is a ruling to make again, not a regression to fix here.
    """

    result, created, evidence = _sync_over_a_local_create(host, view_has_it=False)
    _record(tmp_path, evidence)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "memories=13 (was 13)" in result.stdout and "kept 3 events" in result.stdout
    assert evidence == {
        "case": "create-missing",
        "memory_id": CREATED,
        "create_event_hash": created.event_hash,
        "create_after_hash": created.after_hash,
        "exit_code": 0,
        "events_before": 3,
        "events_after": 3,
        "chain_prefix_kept": True,
        "checkpoint_is_chain": True,
        "root_and_lock_inodes_kept": True,
        "file_present": False,
        "file_sha256": None,
        "file_pulled_from_view": False,
        "replay_hash": created.after_hash,
        "index_fresh_before": False,
        "index_fresh": True,
        "search_hits": [],
        "walrus_published": True,
        "ruling": RULING,
        "risk": BOUNDARY,
    }, json.dumps(evidence, indent=2, sort_keys=True)


# -- acceptance runs -----------------------------------------------------------


@pytest.mark.parametrize("installed", [True, False], ids=["zero-events", "no-vault"])
def test_require_nonzero_refuses_a_baseline_that_proves_nothing(
    host: SyncHost, installed: bool
) -> None:
    if installed:
        _ok(host, CANDIDATE)
        assert hashes(host.vault) == []
        _ok(host, CANDIDATE)  # an ordinary sync accepts an empty history
    host.publish_view({**VIEW, "m50": "never published"})
    result = host.run(CANDIDATE, "--require-nonzero")

    assert result.returncode == 10, result.stdout + result.stderr
    assert " FAIL " in result.stdout
    assert host.vault.exists() == installed
    assert not (host.vault / "memories" / "m50.md").exists()


def test_require_nonzero_passes_on_a_history_with_events(host: SyncHost) -> None:
    _ok(host, CANDIDATE)
    committed = append_access(host.vault, 3)
    host.publish_view({**VIEW, "m50": "published"})
    result = host.run(CANDIDATE, "--require-nonzero")

    assert result.returncode == 0, result.stdout + result.stderr
    assert "kept 3 events" in result.stdout
    assert (host.vault / "memories" / "m50.md").is_file()
    assert hashes(host.vault) == committed


@pytest.mark.parametrize("arguments", [("--require-nonzer",), ("--require-nonzero", "extra")])
def test_unknown_argument_stops_before_anything_is_touched(
    host: SyncHost, arguments: tuple[str, ...]
) -> None:
    result = host.run(CANDIDATE, *arguments)
    assert result.returncode == 2, result.stdout + result.stderr
    assert not host.vault.exists() and not host.state.exists()

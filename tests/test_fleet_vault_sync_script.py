"""End-to-end runs of the sync script against a synthetic, offline host."""

from __future__ import annotations

import hashlib
import json
import re
import shutil
from pathlib import Path

import pytest

from tests.fleet_vault_sync_fixtures import (
    CANDIDATE,
    LEGACY,
    LEGACY_SHA256,
    ROOT,
    SyncHost,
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

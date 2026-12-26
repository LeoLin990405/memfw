"""The publisher and the continuity check, on synthetic vaults."""

from __future__ import annotations

import contextlib
import errno
import importlib.util
import io
import json
import os
import shutil
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.runtime.index import is_search_index_fresh
from tests.fleet_vault_sync_fixtures import (
    ROOT,
    SOURCES,
    append_access,
    hashes,
    search_ids,
    write_memories,
)

_SPEC = importlib.util.spec_from_file_location(
    "fleet_vault_publish", ROOT / "scripts" / "fleet_vault_publish.py"
)
assert _SPEC is not None and _SPEC.loader is not None
fvp: Any = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = fvp
_SPEC.loader.exec_module(fvp)

OLD = {"m0": "old aardvark", "gone": "old gazelle"}
NEW = {"m0": "new buffalo", "added": "new walrus"}


def stage(path: Path, bodies: dict[str, str], *, marker: str = "new") -> Path:
    shutil.rmtree(path, ignore_errors=True)
    path.mkdir()
    write_memories(path / "memories", bodies)
    (path / "concepts").mkdir()
    (path / "concepts" / f"{marker}.md").write_text(f"# {marker}\n", encoding="utf-8")
    (path / "vault.yaml").write_text(f"schema_version: 1\n# {marker}\n", encoding="utf-8")
    MemoryIndex(path / "index.sqlite3").rebuild(Repository(path))
    return path


class Vault:
    def __init__(self, base: Path) -> None:
        self.root = base / "fleet-vault"
        self.next = base / "fleet-vault.next"
        self.state = base / "state"
        self.publish(OLD, marker="old")
        self.committed = append_access(self.root, 5)

    def publish(self, bodies: dict[str, str] = NEW, *, marker: str = "new", **options: Any) -> Any:
        stage(self.next, bodies, marker=marker)
        return fvp.publish(self.root, self.next, self.state, **options)

    def content(self) -> dict[str, bytes]:
        """Everything but the event assets, the lock and the caches."""

        return {
            path.relative_to(self.root).as_posix(): path.read_bytes()
            for name in fvp.CONTENT
            for path in [self.root / name, *(self.root / name).rglob("*")]
            if path.is_file()
        }

    def assert_usable(self) -> None:
        assert hashes(self.root) == self.committed
        assert is_search_index_fresh(Repository(self.root))
        assert not (self.state / "journal.json").exists()
        self.committed += append_access(self.root, 1)
        assert hashes(self.root) == self.committed


@pytest.fixture
def vault(tmp_path: Path) -> Vault:
    return Vault(tmp_path)


def _events(root: Path) -> dict[str, bytes]:
    return {name: (root / name).read_bytes() for name in ("events.jsonl", "events.state.json")}


# -- continuity ----------------------------------------------------------------


def _reset_chain(root: Path) -> None:
    for name in ("events.jsonl", "events.state.json"):
        (root / name).unlink()
    Repository(root).init()


@pytest.mark.parametrize("replacement", [0, 4, 5, 8], ids=["empty", "short", "same", "longer"])
def test_a_valid_chain_that_does_not_contain_the_old_one_is_refused(
    vault: Vault, replacement: int
) -> None:
    """T04, and the 100 -> 120 question: valid and longer is still a loss."""

    before = fvp.Checkpoint.of(fvp.read_chain(vault.root))
    _reset_chain(vault.root)
    append_access(vault.root, replacement)
    chain = fvp.read_chain(vault.root)
    assert len(chain) == replacement  # memfw itself accepts this log
    with pytest.raises(fvp.ContinuityError, match="lost|forked"):
        before.require_prefix_of(chain)

    content = vault.content()
    with pytest.raises(fvp.ContinuityError):
        vault.publish(since=before)
    assert vault.content() == content


def test_a_change_before_the_last_known_event_is_refused() -> None:
    before = fvp.Checkpoint.of(["a", "b", "c"])
    before.require_prefix_of(["a", "b", "c", "d"])
    with pytest.raises(fvp.ContinuityError, match="forked"):
        before.require_prefix_of(["a", "X", "c", "d"])


@pytest.mark.parametrize("name", ["events.jsonl", "events.state.json"])
def test_missing_anchor_is_refused(vault: Vault, name: str) -> None:
    """memfw reads an empty chain without its state as fine; the check must not."""

    _reset_chain(vault.root)
    (vault.root / name).unlink()
    assert hashes(vault.root) == []
    with pytest.raises(fvp.ContinuityError):
        fvp.read_chain(vault.root)


@pytest.mark.parametrize("key", ["event_count", "offset"])
def test_state_that_disagrees_with_the_log_is_refused(vault: Vault, key: str) -> None:
    """memfw reads this chain (it compares the head only), so the check must."""

    path = vault.root / "events.state.json"
    state = json.loads(path.read_text(encoding="utf-8"))
    state[key] += 1
    path.write_text(json.dumps(state), encoding="utf-8")
    assert hashes(vault.root) == vault.committed
    with pytest.raises(fvp.ContinuityError, match=r"events\.state\.json"):
        fvp.read_chain(vault.root)


@pytest.mark.parametrize("name", [".pending.json", ".event-append.pending.json"])
def test_unfinished_transaction_blocks_the_publish(vault: Vault, name: str) -> None:
    """T06: the scene is kept as found."""

    (vault.root / name).write_text("{}", encoding="utf-8")
    content, events = vault.content(), _events(vault.root)
    with pytest.raises(fvp.ContinuityError, match="unfinished"):
        vault.publish()
    assert (vault.content(), _events(vault.root)) == (content, events)
    assert (vault.root / name).read_text(encoding="utf-8") == "{}"


def test_archived_segments_count_as_history(vault: Vault) -> None:
    """T07: compaction shortens events.jsonl but not the logical chain."""

    before = fvp.Checkpoint.of(fvp.read_chain(vault.root))
    Repository(vault.root).compact_log(keep_recent=2)
    assert len((vault.root / "events.jsonl").read_text().splitlines()) == 2
    vault.publish(since=before)
    assert (vault.root / ".log" / "catalog.json").is_file()
    vault.assert_usable()


def test_checkpoint_and_verify_commands(vault: Vault, tmp_path: Path) -> None:
    out = tmp_path / "checkpoint.json"
    assert fvp.main(["checkpoint", str(vault.root), "--out", str(out)]) == 0
    append_access(vault.root, 2)
    verify = ["verify", str(vault.root), "--against", str(out), "--require-nonzero"]
    assert fvp.main(verify) == 0
    _reset_chain(vault.root)
    assert fvp.main(verify) == 10
    out.unlink()
    assert fvp.main(["checkpoint", str(vault.root), "--out", str(out)]) == 0
    assert fvp.main(verify) == 10  # an empty baseline proves nothing


# -- publishing ----------------------------------------------------------------


def test_publish_replaces_content_and_retires_old_caches(vault: Vault) -> None:
    names = (".memory-hybrid.sqlite", ".memory-hybrid.manifest.json", "index.sqlite3-wal")
    for name in names:
        (vault.root / name).write_bytes(b"" if name.endswith("-wal") else b"stale")
    events = _events(vault.root)
    vault.publish()

    assert _events(vault.root) == events
    assert search_ids(vault.root, "walrus") == {"added"}
    assert search_ids(vault.root, "gazelle") == set()
    assert not any((vault.root / name).exists() for name in names)
    vault.assert_usable()


def test_old_generations_are_pruned(vault: Vault) -> None:
    for _ in range(4):
        vault.publish()
    assert len(list((vault.state / "rollback").iterdir())) == fvp.KEEP_GENERATIONS


@pytest.mark.parametrize("broken", ["memories", "index.sqlite3", "stale-index", "vault.yaml"])
def test_bad_staging_is_refused_before_anything_moves(vault: Vault, broken: str) -> None:
    content = vault.content()
    generations = sorted((vault.state / "rollback").iterdir())
    stage(vault.next, NEW)
    if broken == "memories":
        shutil.rmtree(vault.next / "memories")
        (vault.next / "memories").mkdir()
    elif broken == "stale-index":
        (vault.next / "memories" / "added.md").unlink()
    elif broken == "vault.yaml":
        (vault.next / broken).write_text("history_keep: -1\n", encoding="utf-8")
    else:
        (vault.next / broken).unlink()
    with pytest.raises(fvp.PublishError):
        fvp.publish(vault.root, vault.next, vault.state)
    assert sorted((vault.state / "rollback").iterdir()) == generations
    assert vault.content() == content
    vault.assert_usable()


def test_busy_vault_times_out_without_publishing(vault: Vault) -> None:
    content = vault.content()
    held, release = threading.Event(), threading.Event()

    def hold() -> None:
        with Repository(vault.root)._locked():
            held.set()
            release.wait(30)

    thread = threading.Thread(target=hold)
    thread.start()
    try:
        assert held.wait(10)
        with pytest.raises(TimeoutError):
            vault.publish(timeout=0.2)
    finally:
        release.set()
        thread.join()
    assert vault.content() == content
    vault.assert_usable()


# -- failure and crash ---------------------------------------------------------

STEPS = ["journaled", "saved", *fvp.CONTENT, "verified"]


@pytest.mark.parametrize("step", STEPS)
def test_failure_during_publish_restores_the_old_content(vault: Vault, step: str) -> None:
    """T08, in process: for example a full disk."""

    (vault.root / ".memory-hybrid.sqlite").write_bytes(b"old cache")
    content = vault.content()

    def fail(current: str) -> None:
        if current == step:
            raise OSError(28, "No space left on device")

    with pytest.raises(OSError, match="No space"):
        vault.publish(on_step=fail)
    assert vault.content() == content
    assert (vault.root / ".memory-hybrid.sqlite").read_bytes() == b"old cache"
    vault.assert_usable()
    vault.publish()
    assert search_ids(vault.root, "walrus") == {"added"}


def _killed_before_call(number: int, action: Callable[[], Any]) -> bool:
    """Run ``action`` in a child that dies before its Nth file-moving call."""

    pid = os.fork()
    if pid == 0:
        status = 1
        try:
            left = [number]

            def dying(real: Callable[..., Any]) -> Callable[..., Any]:
                def call(*args: Any, **kwargs: Any) -> Any:
                    left[0] -= 1
                    if left[0] < 0:
                        os._exit(9)
                    return real(*args, **kwargs)

                return call

            for name in ("rename", "replace", "link", "unlink"):
                setattr(os, name, dying(getattr(os, name)))
            action()
            status = 0
        finally:
            os._exit(status)
    code = os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])
    assert code in (0, 9), f"child failed instead of being killed: {code}"
    return code == 9


def test_kill_at_every_file_operation_then_recover(tmp_path: Path) -> None:
    """T08, killed: after ``recover`` the content is all old or all new, never mixed.

    Another process commits events between the crash and the recovery, and the
    recovery is itself killed once at a varying point.
    """

    (tmp_path / "reference").mkdir()
    old = Vault(tmp_path / "reference")
    outcomes: list[str] = []
    for number in range(200):
        base = tmp_path / str(number)
        shutil.copytree(tmp_path / "reference", base, symlinks=True)
        vault = Vault.__new__(Vault)
        vault.root, vault.next, vault.state = (
            base / "fleet-vault",
            base / "fleet-vault.next",
            base / "state",
        )
        vault.committed = list(old.committed)
        before = vault.content()
        stage(vault.next, NEW)
        killed = _killed_before_call(number, lambda v=vault: fvp.publish(v.root, v.next, v.state))
        shutil.rmtree(vault.next, ignore_errors=True)  # the next sync starts with this
        vault.committed += append_access(vault.root, 2)
        _killed_before_call(number % 7, lambda v=vault: fvp.recover(v.root, v.state))
        fvp.recover(vault.root, vault.state)

        if vault.content() == before:
            outcomes.append("old")
        else:
            assert {p.stem for p in (vault.root / "memories").iterdir()} == set(NEW)
            assert (vault.root / "concepts" / "new.md").is_file()
            assert "# new" in (vault.root / "vault.yaml").read_text(encoding="utf-8")
            assert search_ids(vault.root, "walrus") == {"added"}
            outcomes.append("new")
        vault.assert_usable()
        if not killed:
            break
    else:
        pytest.fail("the publish never ran to completion")
    assert outcomes == sorted(outcomes, reverse=True)  # old..., then new...
    assert outcomes.count("old") >= 8 and outcomes.count("new") >= 2


def test_index_and_cache_built_by_another_process_after_a_crash_are_not_kept(
    vault: Vault,
) -> None:
    """After a crash a search may index the half-published content; undo that too."""

    content = vault.content()
    stage(vault.next, NEW)

    def die(step: str) -> None:
        if step == "vault.yaml":
            os._exit(9)

    pid = os.fork()
    if pid == 0:
        try:
            fvp.publish(vault.root, vault.next, vault.state, on_step=die)
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 9
    MemoryIndex(vault.root / "index.sqlite3").rebuild(Repository(vault.root))
    assert search_ids(vault.root, "walrus") == {"added"}
    (vault.root / ".memory-hybrid.sqlite").write_bytes(b"built from half-published content")
    fvp.recover(vault.root, vault.state)
    assert vault.content() == content
    assert not (vault.root / ".memory-hybrid.sqlite").exists()
    vault.assert_usable()


# -- the commit point ----------------------------------------------------------


def _phase(vault: Vault) -> str | None:
    path = vault.state / "journal.json"
    return json.loads(path.read_text(encoding="utf-8"))["phase"] if path.exists() else None


def _checkpoint(vault: Vault) -> Any:
    return fvp.Checkpoint.load(vault.state / "checkpoint.json")


@pytest.mark.parametrize("rollback_fails", [False, True])
def test_fsync_error_after_the_commit_record_does_not_undo_the_publish(
    vault: Vault, monkeypatch: pytest.MonkeyPatch, rollback_fails: bool
) -> None:
    """The record is visible, so its directory fsync failing must not start a rollback.

    The second fault hits any rename made after the commit. A rollback would stop
    there, with ``memories`` gone and a journal that still says ``committed``.
    """

    stage(vault.next, NEW)
    sync, rename = fvp._sync_directory, os.rename

    def failing_sync(path: Path) -> None:
        if path == vault.state and _phase(vault) == "committed":
            raise OSError(5, "directory fsync")
        sync(path)

    renames: list[Any] = []

    def failing_rename(source: Any, target: Any) -> None:
        if _phase(vault) == "committed":
            renames.append(source)
            if rollback_fails and len(renames) > 1:
                raise OSError(5, "rollback")
        rename(source, target)

    with monkeypatch.context() as patch:
        patch.setattr(fvp, "_sync_directory", failing_sync)
        patch.setattr(os, "rename", failing_rename)
        code = fvp.main(["publish", str(vault.root), str(vault.next), str(vault.state)])
    assert code == 13  # published, not fully recorded
    assert renames == []
    assert _phase(vault) == "committed"
    assert search_ids(vault.root, "walrus") == {"added"}

    fvp.recover(vault.root, vault.state)
    assert {path.stem for path in (vault.root / "memories").iterdir()} == set(NEW)
    assert _checkpoint(vault) == fvp.Checkpoint.of(vault.committed)
    vault.assert_usable()


@pytest.mark.parametrize("number", range(8))
def test_rollback_that_fails_half_way_is_finished_by_recover(
    vault: Vault, monkeypatch: pytest.MonkeyPatch, number: int
) -> None:
    """Before the commit the journal must keep saying so until the rollback is done."""

    content = vault.content()
    left = [number]
    rename = os.rename

    def failing_rename(source: Any, target: Any) -> None:
        left[0] -= 1
        if left[0] < 0:
            raise OSError(5, "rollback")
        rename(source, target)

    def fail(step: str) -> None:
        if step == "verified":
            monkeypatch.setattr(os, "rename", failing_rename)
            raise OSError(28, "No space left on device")

    with pytest.raises(OSError, match="rollback"):
        vault.publish(on_step=fail)
    assert _phase(vault) == "publishing"
    monkeypatch.setattr(os, "rename", rename)
    fvp.recover(vault.root, vault.state)
    assert vault.content() == content
    vault.assert_usable()


def _stop_after_commit(vault: Vault) -> None:
    class Stop(BaseException):
        pass

    def stop(step: str) -> None:
        if step == "committed":
            raise Stop

    with pytest.raises(Stop):
        vault.publish(on_step=stop)
    assert _phase(vault) == "committed"


@pytest.mark.parametrize("name", fvp.CONTENT)
@pytest.mark.parametrize("damage", ["live-missing", "backup-put-back"])
def test_commit_record_that_contradicts_the_directory_is_kept(
    vault: Vault, name: str, damage: str
) -> None:
    """``recover`` must not drop the journal on the word ``committed`` alone."""

    _stop_after_commit(vault)
    journal = json.loads((vault.state / "journal.json").read_text(encoding="utf-8"))
    backup = vault.state / "rollback" / journal["generation"]
    os.rename(vault.root / name, vault.state / "moved-away")
    if damage == "backup-put-back":
        os.rename(backup / name, vault.root / name)
    for _ in range(2):
        with pytest.raises(fvp.PublishError, match=name):
            fvp.recover(vault.root, vault.state)
        assert _phase(vault) == "committed"
    assert backup.is_dir()
    assert hashes(vault.root) == vault.committed


def test_recover_checks_the_history_before_it_drops_a_commit_record(vault: Vault) -> None:
    _stop_after_commit(vault)
    assert _checkpoint(vault).event_count == 0
    _reset_chain(vault.root)
    append_access(vault.root, 8)
    for _ in range(2):
        with pytest.raises(fvp.ContinuityError, match="forked"):
            fvp.recover(vault.root, vault.state)
        assert _phase(vault) == "committed"


@pytest.mark.parametrize("step", ["checkpoint", "journal"])
@pytest.mark.parametrize(("command", "code"), [("start", 13), ("recover", 13), ("publish", 11)])
def test_disk_full_while_a_committed_publish_is_recorded_is_a_follow_up_failure(
    vault: Vault, monkeypatch: pytest.MonkeyPatch, command: str, code: int, step: str
) -> None:
    """The earlier content is live. Only ``publish`` has new content that is not."""

    _stop_after_commit(vault)
    stage(vault.next, OLD)
    content, journal = vault.content(), vault.state / "journal.json"
    arguments = [command, str(vault.root), str(vault.state)]
    if command == "publish":
        arguments.insert(2, str(vault.next))
    write, unlink = fvp._write_json, Path.unlink

    def full(path: Path) -> None:
        if path == (journal if step == "journal" else vault.state / "checkpoint.json"):
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC), str(path))

    def failing_write(path: Path, value: Any) -> None:
        full(path)
        write(path, value)

    def failing_unlink(path: Path, missing_ok: bool = False) -> None:
        full(path)
        unlink(path, missing_ok=missing_ok)

    with monkeypatch.context() as patch:
        patch.setattr(fvp, "_write_json", failing_write)
        patch.setattr(Path, "unlink", failing_unlink)
        for _ in range(2):
            assert fvp.main(arguments) == code
            assert _phase(vault) == "committed"
            assert vault.content() == content
    assert _recover(vault) == 0
    assert _checkpoint(vault) == fvp.Checkpoint.of(vault.committed)
    assert vault.content() == content
    vault.assert_usable()


def test_recover_does_not_weaken_a_newer_checkpoint(vault: Vault, tmp_path: Path) -> None:
    _stop_after_commit(vault)
    vault.committed += append_access(vault.root, 2)
    newer = fvp.Checkpoint.of(vault.committed)
    fvp._write_json(vault.state / "checkpoint.json", fvp.asdict(newer))
    fvp.recover(vault.root, vault.state)
    assert _checkpoint(vault) == newer
    vault.assert_usable()


def test_checkpoint_command_does_not_replace_a_stronger_anchor(
    vault: Vault, tmp_path: Path
) -> None:
    out = tmp_path / "start.json"
    command = ["checkpoint", str(vault.root), "--out", str(out)]
    assert fvp.main(command) == 0
    vault.committed += append_access(vault.root, 1)
    assert fvp.main(command) == 0  # it may grow
    anchor = out.read_bytes()
    _reset_chain(vault.root)
    assert fvp.main(command) == 10
    assert out.read_bytes() == anchor


def test_vault_that_vanished_with_an_open_journal_is_not_recreated(vault: Vault) -> None:
    _stop_after_commit(vault)
    shutil.rmtree(vault.root)
    with pytest.raises(fvp.ContinuityError, match="journal"):
        vault.publish()
    assert not vault.root.exists()
    assert _phase(vault) == "committed"


# -- history evidence before the commit ----------------------------------------


def _die_in_publish(vault: Vault, step: str) -> None:
    """Kill a publish at ``step``, before its commit record."""

    stage(vault.next, NEW)
    pid = os.fork()
    if pid == 0:
        try:
            fvp.publish(
                vault.root,
                vault.next,
                vault.state,
                on_step=lambda current: os._exit(9) if current == step else None,
            )
        finally:
            os._exit(1)
    assert os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1]) == 9
    assert _phase(vault) == "publishing"


def _put_events(root: Path, events: dict[str, bytes]) -> None:
    for name, data in events.items():
        (root / name).write_bytes(data)


def _damage_chain(vault: Vault, damage: str, five: dict[str, bytes]) -> None:
    if damage == "short":
        _put_events(vault.root, five)
        return
    _reset_chain(vault.root)
    append_access(vault.root, {"forked": 7, "forked-longer": 9}[damage])


def _recover(vault: Vault) -> int:
    return int(fvp.main(["recover", str(vault.root), str(vault.state)]))


@pytest.mark.parametrize("damage", ["short", "forked", "forked-longer"])
@pytest.mark.parametrize("step", STEPS)
def test_kill_before_the_commit_does_not_lose_the_history_evidence(
    vault: Vault, step: str, damage: str
) -> None:
    """The journal saw 7 events; with 5, or 7 others, nothing may report success."""

    content, five = vault.content(), _events(vault.root)
    since = fvp.Checkpoint.of(vault.committed)
    vault.committed += append_access(vault.root, 2)
    seven = _events(vault.root)
    _die_in_publish(vault, step)
    _damage_chain(vault, damage, five)

    for _ in range(2):  # refusing once must not use the evidence up
        assert _recover(vault) == 10
        assert _phase(vault) == "publishing"
        assert vault.content() == content  # derived content is back all the same
    with pytest.raises(fvp.ContinuityError):
        vault.publish(since=since)
    assert _phase(vault) == "publishing"

    _put_events(vault.root, seven)
    assert _recover(vault) == 0
    assert _checkpoint(vault) == fvp.Checkpoint.of(vault.committed)
    vault.publish(since=since)
    vault.assert_usable()


def test_recovery_keeps_the_evidence_of_an_undone_publish(vault: Vault) -> None:
    """Control: the chain only grew. And the journal's evidence outlives the journal."""

    five = _events(vault.root)
    vault.committed += append_access(vault.root, 2)
    seen = fvp.Checkpoint.of(vault.committed)
    _die_in_publish(vault, "verified")
    vault.committed += append_access(vault.root, 1)
    assert _recover(vault) == 0
    assert _checkpoint(vault) == seen
    vault.assert_usable()

    _put_events(vault.root, five)
    assert _recover(vault) == 10  # no journal any more, the checkpoint speaks
    with pytest.raises(fvp.ContinuityError, match="lost"):
        vault.publish()


def test_rollback_killed_anywhere_still_leaves_evidence(tmp_path: Path) -> None:
    """Kill the recovery before each file operation, then shorten the chain."""

    (tmp_path / "reference").mkdir()
    reference = Vault(tmp_path / "reference")
    five = _events(reference.root)
    reference.committed += append_access(reference.root, 2)
    _die_in_publish(reference, "verified")
    for number in range(100):
        base = tmp_path / str(number)
        shutil.copytree(tmp_path / "reference", base, symlinks=True)
        vault = Vault.__new__(Vault)
        vault.root, vault.state = base / "fleet-vault", base / "state"
        killed = _killed_before_call(number, lambda v=vault: fvp.recover(v.root, v.state))
        seven = _events(vault.root)
        _put_events(vault.root, five)
        assert _recover(vault) == 10, f"killed before call {number}"
        assert _recover(vault) == 10
        _put_events(vault.root, seven)
        assert _recover(vault) == 0
        assert _checkpoint(vault).event_count == 7
        if not killed:
            break
    else:
        pytest.fail("the recovery never ran to completion")
    assert number >= 8


def test_failed_publish_records_the_history_before_it_drops_the_journal(vault: Vault) -> None:
    def fail(step: str) -> None:
        if step == "verified":
            raise OSError(28, "No space left on device")

    with pytest.raises(OSError, match="No space"):
        vault.publish(on_step=fail)
    assert _phase(vault) is None
    assert _checkpoint(vault) == fvp.Checkpoint.of(vault.committed)


def test_failed_publish_keeps_the_journal_if_the_history_is_gone(vault: Vault) -> None:
    """The in-process rollback, with the chain replaced behind the lock's back."""

    content, five = vault.content(), _events(vault.root)
    vault.committed += append_access(vault.root, 2)
    seven = _events(vault.root)

    def swap(step: str) -> None:
        if step == "saved":
            _put_events(vault.root, five)

    with pytest.raises(fvp.ContinuityError, match="lost"):
        vault.publish(on_step=swap)
    assert vault.content() == content
    assert _phase(vault) == "publishing"
    assert _recover(vault) == 10
    _put_events(vault.root, seven)
    assert _recover(vault) == 0
    vault.assert_usable()


@pytest.mark.parametrize("damage", ["short", "forked", "forked-longer"])
def test_history_replaced_right_after_the_commit_is_not_reported_as_kept(
    vault: Vault, damage: str
) -> None:
    """The commit drops the journal on the same terms as a recovery does."""

    five = _events(vault.root)
    vault.committed += append_access(vault.root, 2)
    seven = _events(vault.root)
    _damage_chain(vault, damage, five)  # made beforehand: the publish holds the lock
    damaged = _events(vault.root)
    _put_events(vault.root, seven)

    def swap(step: str) -> None:
        if step == "committed":
            _put_events(vault.root, damaged)

    with pytest.raises(fvp.ContinuityError, match="lost|forked"):
        vault.publish(on_step=swap)
    for _ in range(2):
        assert _phase(vault) == "committed"
        assert _recover(vault) == 10
    _put_events(vault.root, seven)
    assert _recover(vault) == 0
    assert _checkpoint(vault) == fvp.Checkpoint.of(vault.committed)
    assert search_ids(vault.root, "walrus") == {"added"}  # the commit itself stands
    vault.assert_usable()


# -- evidence that cannot be read ----------------------------------------------


@contextlib.contextmanager
def _unreadable_metadata(path: Path, code: int) -> Iterator[None]:
    """``stat`` and ``lstat`` of one path fail; ``exists`` and ``lexists`` then say False."""

    def failing(real: Callable[..., Any]) -> Callable[..., Any]:
        def call(target: Any, *args: Any, **kwargs: Any) -> Any:
            if not isinstance(target, int) and os.fspath(target) == str(path):
                raise OSError(code, os.strerror(code), str(path))
            return real(target, *args, **kwargs)

        return call

    with pytest.MonkeyPatch.context() as patch:
        # Newer Pythons answer exists() in C, without a call to os.stat.
        for name in ("exists", "lexists"):
            real = getattr(os.path, name)
            patch.setattr(os.path, name, lambda p, real=real: os.fspath(p) != str(path) and real(p))
        for name in ("stat", "lstat"):
            patch.setattr(os, name, failing(getattr(os, name)))
        yield


EVIDENCE = ["checkpoint.json", "sync-start.json", "published.json", "journal.json"]


def _seven_known_to(vault: Vault, record: str) -> dict[str, bytes]:
    """Only ``record`` knows 7 events. Returns the 5 the other records know."""

    vault.publish()
    five = _events(vault.root)
    vault.committed += append_access(vault.root, 2)
    if record == "journal.json":
        _die_in_publish(vault, "verified")
    else:
        fvp._write_json(vault.state / record, fvp.asdict(fvp.Checkpoint.of(vault.committed)))
    return five


def _records(vault: Vault) -> dict[str, bytes]:
    return {path.name: path.read_bytes() for path in vault.state.glob("*.json")}


@pytest.mark.parametrize("code", [errno.EIO, errno.EACCES], ids=["EIO", "EACCES"])
@pytest.mark.parametrize("command", ["start", "recover", "publish"])
@pytest.mark.parametrize("record", EVIDENCE)
def test_unreadable_evidence_is_not_missing_evidence(
    vault: Vault, record: str, command: str, code: int
) -> None:
    """If it read as absent, the shorter chain would become the new baseline."""

    five = _seven_known_to(vault, record)
    seven = _events(vault.root)
    _put_events(vault.root, five)
    records = _records(vault)
    stage(vault.next, NEW)
    arguments = [command, str(vault.root), str(vault.state)]
    if command == "publish":
        arguments.insert(2, str(vault.next))

    with _unreadable_metadata(vault.state / record, code):
        assert fvp.main(arguments) == 10
    assert _records(vault) == records
    assert fvp.main(arguments) == 10  # readable again, and still known
    assert _records(vault) == records
    _put_events(vault.root, seven)
    assert fvp.main(["start", str(vault.root), str(vault.state)]) == 0


@pytest.mark.parametrize("record", EVIDENCE)
def test_evidence_that_is_a_dangling_link_is_not_missing(vault: Vault, record: str) -> None:
    vault.publish()
    path = vault.state / record
    path.unlink(missing_ok=True)
    path.symlink_to(vault.state / "not-there")
    for _ in range(2):
        assert fvp.main(["start", str(vault.root), str(vault.state)]) == 10
        assert path.is_symlink()


def test_unreadable_vault_root_is_not_a_first_install(vault: Vault) -> None:
    """Even when nothing on record holds an event."""

    assert _checkpoint(vault).event_count == 0
    with _unreadable_metadata(vault.root, errno.EIO):
        assert fvp.main(["start", str(vault.root), str(vault.state)]) == 10
    assert not (vault.state / "sync-start.json").exists()


def test_vault_root_that_is_a_dangling_link_is_refused_and_not_filled_in(
    vault: Vault, tmp_path: Path
) -> None:
    """Taking the lock would create the directory the link points to."""

    vault.root.rename(tmp_path / "moved-away")
    vault.root.symlink_to(tmp_path / "not-there")
    assert fvp.main(["start", str(vault.root), str(vault.state)]) == 10
    assert not (tmp_path / "not-there").exists()


def test_start_refuses_a_linked_vault_root_as_the_publish_does(
    vault: Vault, tmp_path: Path
) -> None:
    vault.root.rename(tmp_path / "moved-away")
    vault.root.symlink_to(tmp_path / "moved-away")
    records = _records(vault)
    assert fvp.main(["start", str(vault.root), str(vault.state)]) == 11
    assert _records(vault) == records


@pytest.mark.parametrize("fault", ["EIO", "dangling"])
def test_checkpoint_command_does_not_replace_an_anchor_it_cannot_read(
    vault: Vault, tmp_path: Path, fault: str
) -> None:
    out = tmp_path / "anchor.json"
    command = ["checkpoint", str(vault.root), "--out", str(out)]
    if fault == "dangling":
        out.symlink_to(tmp_path / "not-there")
        assert fvp.main(command) == 10
        assert out.is_symlink()
        return
    assert fvp.main(command) == 0
    anchor = out.read_bytes()
    append_access(vault.root, 1)
    with _unreadable_metadata(out, errno.EIO):
        assert fvp.main(command) == 10
    assert out.read_bytes() == anchor


def test_rollback_stops_at_a_backup_it_cannot_read(vault: Vault) -> None:
    """Taken for absent, the old content would stay in the backup and the journal would go."""

    content = vault.content()
    _die_in_publish(vault, "verified")
    journal = json.loads((vault.state / "journal.json").read_text(encoding="utf-8"))
    backup = vault.state / "rollback" / journal["generation"] / "memories"
    with _unreadable_metadata(backup, errno.EIO):
        assert _recover(vault) == 11
    assert _phase(vault) == "publishing"
    assert _recover(vault) == 0
    assert vault.content() == content
    vault.assert_usable()


# -- the check after a sync ----------------------------------------------------


def _finish(vault: Vault, published: Any, *options: str, started: Any = None) -> list[str]:
    """The command line of ``finish``; ``started`` and ``published`` are the caller's copies."""

    before, receipt = (json.dumps(x and fvp.asdict(x)) for x in (started, published))
    command = ["finish", str(vault.root), str(vault.state)]
    return [*command, "--started", before, "--published", receipt, *options]


@pytest.mark.parametrize("record", ["checkpoint.json", "sync-start.json"])
def test_finish_checks_every_record(vault: Vault, record: str) -> None:
    weaker = fvp.Checkpoint.of(vault.committed[:5])
    command = _finish(vault, weaker, "--require-nonzero")
    five = _seven_known_to(vault, record)
    for name in {"checkpoint.json", "sync-start.json"} - {record}:
        fvp._write_json(vault.state / name, fvp.asdict(weaker))
    # START may only be dropped once checkpoint.json covers it, even if the chain is whole.
    assert fvp.main(command) == (0 if record == "checkpoint.json" else 10)
    with _unreadable_metadata(vault.state / record, errno.EIO):
        assert fvp.main(command) == 10
    _put_events(vault.root, five)
    assert fvp.main(command) == 10


def test_finish_needs_the_checkpoint_of_the_publish(vault: Vault) -> None:
    """No evidence at all is not evidence that the history was kept."""

    command = _finish(vault, _checkpoint(vault))
    assert fvp.main(command) == 0
    assert fvp.main([*command, "--require-nonzero"]) == 10  # it holds no events
    (vault.state / "checkpoint.json").unlink()
    assert fvp.main(command) == 10


def _forked(vault: Vault, five: dict[str, bytes]) -> None:
    """Replace events 6 and 7 with two others, and let checkpoint.json agree with them."""

    _put_events(vault.root, five)
    append_access(vault.root, 2)
    forked = fvp.Checkpoint.of(hashes(vault.root))
    fvp._write_json(vault.state / "checkpoint.json", fvp.asdict(forked))


@pytest.mark.parametrize("fault", ["checkpoint", "both", "forked"])
def test_finish_holds_the_records_against_what_the_publish_returned(
    vault: Vault, capsys: pytest.CaptureFixture[str], fault: str
) -> None:
    """The publish kept 7 events. The files on disk cannot vouch for themselves."""

    five = _events(vault.root)
    assert fvp.main(["start", str(vault.root), str(vault.state)]) == 0
    vault.committed += append_access(vault.root, 2)
    published = vault.publish()
    seven = _events(vault.root)
    assert published.event_count == 7
    start, latest = vault.state / "sync-start.json", vault.state / "checkpoint.json"
    if fault == "forked":
        _forked(vault, five)
    else:
        shutil.copy2(start, latest)
        if fault == "both":
            _put_events(vault.root, five)
    capsys.readouterr()
    assert fvp.main(_finish(vault, published, "--require-nonzero")) == 10
    output = capsys.readouterr()
    assert output.out == "" and "HISTORY: " in output.err
    assert fvp.Checkpoint.load(start).event_count == 5

    # What the publish returned outlives the process, so the next run knows the 7 as well.
    code = 0 if fault == "checkpoint" else 10
    assert fvp.main(["start", str(vault.root), str(vault.state)]) == code
    if fault == "both":
        _put_events(vault.root, seven)
        assert fvp.main(["start", str(vault.root), str(vault.state)]) == 0


@pytest.mark.parametrize("option", ["--started", "--published"])
@pytest.mark.parametrize("receipt", ["", "{}", "[]", '{"event_count": 5}', "kept 5 events"])
def test_finish_refuses_an_unusable_receipt(vault: Vault, receipt: str, option: str) -> None:
    command = _finish(vault, _checkpoint(vault))
    command[command.index(option) + 1] = receipt
    assert fvp.main(command) == 10


def test_only_the_start_may_have_had_no_vault(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A first install starts with ``null``. A publish never ends with it."""

    root, state = tmp_path / "vault", tmp_path / "state"
    state.mkdir()
    assert fvp.main(["start", str(root), str(state)]) == 0
    started = capsys.readouterr().out.strip()
    assert started == "null"
    staged = stage(tmp_path / "next", NEW)
    assert fvp.main(["publish", str(root), str(staged), str(state), "--started", started]) == 0
    published = capsys.readouterr().out.strip()
    command = ["finish", str(root), str(state), "--started", started, "--published"]
    assert fvp.main([*command, "null"]) == 10
    assert fvp.main([*command, published]) == 0


@pytest.mark.parametrize("command", ["publish", "finish"])
def test_what_the_start_returned_outlives_a_failure(vault: Vault, command: str) -> None:
    """START and the chain went back to 5 events; only the caller's copy still says 7."""

    five, weak = _events(vault.root), fvp.Checkpoint.of(vault.committed)
    vault.publish()
    vault.committed += append_access(vault.root, 2)
    seven, started = _events(vault.root), fvp.Checkpoint.of(vault.committed)
    start = vault.state / "sync-start.json"
    fvp._write_json(start, fvp.asdict(weak))
    _put_events(vault.root, five)
    if command == "publish":
        stage(vault.next, NEW)
        arguments = [command, str(vault.root), str(vault.next), str(vault.state)]
        arguments += ["--started", json.dumps(fvp.asdict(started))]
    else:
        arguments = _finish(vault, weak, started=started)
    assert fvp.main(arguments) == 10
    assert fvp.Checkpoint.load(start) == started
    assert fvp.main(["start", str(vault.root), str(vault.state)]) == 10
    _put_events(vault.root, seven)
    assert fvp.main(["start", str(vault.root), str(vault.state)]) == 0


@pytest.mark.parametrize("known", [None, 3, 5, 7, "unreadable"])
def test_a_record_is_never_replaced_by_a_weaker_one(
    vault: Vault, capsys: pytest.CaptureFixture[str], known: Any
) -> None:
    path, record = vault.state / "published.json", fvp.Checkpoint.of(vault.committed)
    vault.committed += append_access(vault.root, 2)
    if known == "unreadable":
        path.write_text("{", encoding="utf-8")
    elif known is not None:
        fvp._write_json(path, fvp.asdict(fvp.Checkpoint.of(vault.committed[:known])))
    fvp._hand_on(path, record)
    if known == "unreadable":
        assert path.read_text(encoding="utf-8") == "{"
    else:
        assert fvp.Checkpoint.load(path).event_count == max(known or 0, 5)
    # Whichever of two records is not in the file is in the log.
    dropped = {3: 3, 7: 5, "unreadable": 5}.get(known)
    error = capsys.readouterr().err
    assert (f"event_count={dropped}," in error) if dropped else error == ""


@pytest.mark.parametrize("step", ["write", "unlink"])
def test_finish_that_cannot_record_is_a_follow_up_failure(
    vault: Vault, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    """The content is live, so it is 13 and not 11, and no record is given up."""

    vault.publish()
    published = _checkpoint(vault)
    assert fvp.main(["start", str(vault.root), str(vault.state)]) == 0
    append_access(vault.root, 2)
    write, unlink = fvp._write_json, Path.unlink

    def full(path: Path, value: Any) -> None:
        if path.name == "checkpoint.json":
            raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        write(path, value)

    def failing(path: Path, missing_ok: bool = False) -> None:
        if path.name == "sync-start.json":
            raise OSError(errno.EIO, os.strerror(errno.EIO))
        unlink(path, missing_ok=missing_ok)

    command = _finish(vault, published, started=published)
    with monkeypatch.context() as patch:
        if step == "write":
            patch.setattr(fvp, "_write_json", full)
        else:
            patch.setattr(Path, "unlink", failing)
        assert fvp.main(command) == 13
    assert _checkpoint(vault).event_count == (5 if step == "write" else 7)
    for name in ("sync-start.json", "published.json"):
        assert fvp.Checkpoint.load(vault.state / name) == published
    assert fvp.main(command) == 0
    assert _checkpoint(vault).event_count == 7
    assert set(_records(vault)) == {"checkpoint.json"}


def test_finish_accepts_an_earlier_receipt_without_events(vault: Vault) -> None:
    """It says nothing about this sync, so ``--require-nonzero`` is not about it."""

    vault.publish()
    fvp._write_json(vault.state / "published.json", fvp.asdict(fvp.Checkpoint.of([])))
    assert fvp.main(_finish(vault, _checkpoint(vault), "--require-nonzero")) == 0
    assert not (vault.state / "published.json").exists()


def test_publish_prints_the_checkpoint_it_kept(
    vault: Vault, capsys: pytest.CaptureFixture[str]
) -> None:
    stage(vault.next, NEW)
    assert fvp.main(["publish", str(vault.root), str(vault.next), str(vault.state)]) == 0
    assert fvp.Checkpoint.parse(json.loads(capsys.readouterr().out)) == _checkpoint(vault)


@contextlib.contextmanager
def _after_first_load(path: Path, change: Callable[[], None]) -> Iterator[None]:
    """Run ``change`` once, right after ``path`` has been read as a checkpoint."""

    load, pending = fvp.Checkpoint.load, [change]

    def racing(target: Path) -> Any:
        loaded = load(target)
        if target == path and pending:
            pending.pop()()
        return loaded

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(fvp.Checkpoint, "load", racing)
        yield
    assert not pending  # otherwise nothing raced


@pytest.mark.parametrize("race", ["none", "removed", "weakened"])
def test_finish_checks_the_checkpoint_it_reports(
    vault: Vault, capsys: pytest.CaptureFixture[str], race: str
) -> None:
    """5 -> 7 -> 5: a second read of the record must not decide what is checked."""

    five = _events(vault.root)
    command = _finish(vault, fvp.Checkpoint.of(vault.committed), "--require-nonzero")
    assert fvp.main(["start", str(vault.root), str(vault.state)]) == 0
    vault.committed += append_access(vault.root, 2)
    vault.publish()
    _put_events(vault.root, five)
    start, latest = vault.state / "sync-start.json", vault.state / "checkpoint.json"
    assert fvp.Checkpoint.load(start).event_count == 5
    assert _checkpoint(vault).event_count == 7
    capsys.readouterr()

    changes: dict[str, Callable[[], Any]] = {
        "removed": latest.unlink,
        "weakened": lambda: shutil.copy2(start, latest),
    }
    racing = _after_first_load(latest, changes[race]) if race in changes else None
    with racing or contextlib.nullcontext():
        code = fvp.main(command)
    output = capsys.readouterr()
    assert (code, output.out) == (10, "")
    assert "history lost: 7 events -> 5" in output.err


def test_finish_does_not_pass_require_nonzero_without_any_record(vault: Vault) -> None:
    """``all([])`` is true, so records that vanish must not count as nonzero ones."""

    command = _finish(vault, _checkpoint(vault), "--require-nonzero")
    latest, start = vault.state / "checkpoint.json", vault.state / "sync-start.json"
    assert fvp.main(["start", str(vault.root), str(vault.state)]) == 0
    assert _checkpoint(vault).event_count == 0

    def vanish() -> None:
        latest.unlink()
        start.unlink()

    with _after_first_load(latest, vanish):
        assert fvp.main(command) == 10
    assert fvp.main(command) == 10


# -- counting for the shrink guard ---------------------------------------------


def test_count_tells_an_absent_directory_from_one_it_cannot_read(
    vault: Vault, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    memories = vault.root / "memories"
    (memories / "note.txt").write_text("not a memory", encoding="utf-8")
    (memories / "folder.md").mkdir()
    assert fvp.main(["count", str(memories)]) == 0
    assert capsys.readouterr().out == "2\n"
    assert fvp.main(["count", str(tmp_path / "absent")]) == 0
    assert capsys.readouterr().out == "0\n"

    (tmp_path / "dangling").symlink_to(tmp_path / "absent")
    (tmp_path / "file").write_text("", encoding="utf-8")
    for name in ("dangling", "file"):
        assert fvp.main(["count", str(tmp_path / name)]) == 11
    with _unreadable_metadata(memories, errno.EIO):
        assert fvp.main(["count", str(memories)]) == 11
    assert capsys.readouterr().out == ""


# -- the check before a sync ---------------------------------------------------


@pytest.mark.parametrize("damage", ["short", "forked", "forked-longer"])
@pytest.mark.parametrize("record", ["checkpoint.json", "sync-start.json"])
def test_start_checks_every_record_before_it_writes_a_baseline(
    vault: Vault, record: str, damage: str
) -> None:
    five = _events(vault.root)
    vault.committed += append_access(vault.root, 2)
    seven = _events(vault.root)
    fvp._write_json(vault.state / record, fvp.asdict(fvp.Checkpoint.of(vault.committed)))
    records = {path.name: path.read_bytes() for path in vault.state.glob("*.json")}
    _damage_chain(vault, damage, five)

    command = ["start", str(vault.root), str(vault.state)]
    for _ in range(2):
        assert fvp.main(command) == 10
        assert {path.name: path.read_bytes() for path in vault.state.glob("*.json")} == records
    _put_events(vault.root, seven)
    vault.committed += append_access(vault.root, 1)
    assert fvp.main(command) == 0
    start = fvp.Checkpoint.load(vault.state / "sync-start.json")
    assert start == fvp.Checkpoint.of(vault.committed)


@pytest.mark.parametrize("record", ["checkpoint.json", "sync-start.json"])
def test_vault_that_vanished_is_not_a_first_install(vault: Vault, record: str) -> None:
    fvp._write_json(vault.state / record, fvp.asdict(fvp.Checkpoint.of(vault.committed)))
    shutil.rmtree(vault.root)
    assert fvp.main(["start", str(vault.root), str(vault.state)]) == 10
    with pytest.raises(fvp.ContinuityError, match="lost"):
        vault.publish()
    assert not vault.root.exists()


# -- first install -------------------------------------------------------------


def _kill_first_install(base: Path, number: int) -> bool:
    """Die before the Nth file operation, with every mkdir counted as one."""

    def install() -> None:
        # Only here, in the child: _killed_before_call has wrapped os.unlink by now.
        mkdir, counted = os.mkdir, os.unlink

        def dying_mkdir(*args: Any, **kwargs: Any) -> None:
            with contextlib.suppress(FileNotFoundError):
                counted(base / "no-such-file")  # counts, and dies when it is the turn
            mkdir(*args, **kwargs)

        os.mkdir = dying_mkdir
        fvp.publish(base / "fleet-vault", base / "fleet-vault.next", base / "state")

    return _killed_before_call(number, install)


def test_first_install_killed_anywhere_is_finished_by_the_next_sync(tmp_path: Path) -> None:
    """A vault root without its event files would be refused (exit 10) for ever."""

    stage(tmp_path / "staged", NEW)
    for number in range(200):
        base = tmp_path / str(number)
        base.mkdir()
        shutil.copytree(tmp_path / "staged", base / "fleet-vault.next")
        killed = _kill_first_install(base, number)
        vault, state = base / "fleet-vault", base / "state"
        if vault.exists():  # what the script does before anything else
            fvp.recover(vault, state)
            assert fvp.read_chain(vault) == [], f"killed before call {number}"
        shutil.rmtree(base / "fleet-vault.next")  # as the script does; consumed in part
        shutil.copytree(tmp_path / "staged", base / "fleet-vault.next")
        fvp.publish(vault, base / "fleet-vault.next", state)
        assert search_ids(vault, "walrus") == {"added"}
        assert vault.stat().st_mode & 0o777 == 0o700
        assert not (state / "new-vault").exists()
        if not killed:
            break
    else:
        pytest.fail("the first install never ran to completion")
    assert number >= 10


def test_an_existing_root_without_event_files_is_still_refused(tmp_path: Path) -> None:
    """It may be a damaged vault, so the publisher must not make a new history in it."""

    stage(tmp_path / "next", NEW)
    (tmp_path / "vault").mkdir()
    with pytest.raises(fvp.ContinuityError):
        fvp.publish(tmp_path / "vault", tmp_path / "next", tmp_path / "state")
    assert not (tmp_path / "vault" / "memories").exists()


# -- concurrency ---------------------------------------------------------------

_WRITER = """
import sys, time
from pathlib import Path
from tests.fleet_vault_sync_fixtures import append_access
print("ready", flush=True)
while not Path(sys.argv[2]).exists():
    print(append_access(Path(sys.argv[1]), 1)[0], flush=True)
    time.sleep(0.02)
"""


@contextlib.contextmanager
def _killed_after(seconds: float, processes: list[subprocess.Popen[str]]) -> Iterator[None]:
    """Bound blocking reads from ``processes``: a kill closes the pipes, so they end."""

    def kill() -> None:
        for process in processes:
            process.kill()

    watchdog = threading.Timer(seconds, kill)
    watchdog.start()
    try:
        yield
    finally:
        watchdog.cancel()


def test_a_stuck_writer_cannot_block_the_reader() -> None:
    code = "import time; print('ready', flush=True); time.sleep(120)"
    with subprocess.Popen(
        [sys.executable, "-c", code], stdout=subprocess.PIPE, text=True
    ) as process:
        assert process.stdout is not None
        with _killed_after(60, [process]):  # a slow start is not what this is about
            assert process.stdout.readline() == "ready\n"
        with _killed_after(0.2, [process]):
            assert process.stdout.read() == ""
            assert process.wait(timeout=10) < 0  # by the signal, not by finishing


def test_events_committed_by_other_processes_during_publishes_survive(
    vault: Vault, tmp_path: Path
) -> None:
    """T05: every acknowledged append is in the chain exactly once."""

    stop = tmp_path / "stop"
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(map(str, (ROOT, *SOURCES))),
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    writers = [
        subprocess.Popen(
            [sys.executable, "-c", _WRITER, str(vault.root), str(stop)],
            env=env,
            stdout=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    during = 0
    try:
        with _killed_after(60, writers):
            for writer in writers:
                assert writer.stdout is not None
                assert writer.stdout.readline() == "ready\n"
        for number in range(6):
            before = fvp.Checkpoint.of(fvp.read_chain(vault.root))
            vault.publish(NEW if number % 2 else OLD, since=before)
            chain = fvp.read_chain(vault.root)
            before.require_prefix_of(chain)
            during += len(chain) - before.event_count
    finally:
        stop.touch()
        # Not communicate(): it skips what readline() above has already buffered.
        with _killed_after(60, writers):
            acknowledged = [line for w in writers if w.stdout for line in w.stdout.read().split()]
            for writer in writers:
                writer.wait(timeout=90)
    assert all(writer.returncode == 0 for writer in writers)
    assert during > 0  # otherwise nothing raced
    chain = hashes(vault.root)
    assert len(chain) == len(set(chain)) == len(vault.committed) + len(acknowledged)
    assert set(chain) == {*vault.committed, *acknowledged}


def test_writer_blocked_by_a_publish_commits_after_it(vault: Vault) -> None:
    """T05, fixed interleaving: the append starts while the content is half new."""

    appended: list[str] = []
    writer = threading.Thread(target=lambda: appended.extend(append_access(vault.root, 1)))
    seen_blocked: list[bool] = []

    def start(step: str) -> None:
        if step == "memories":
            writer.start()
            writer.join(0.5)
            seen_blocked.append(writer.is_alive())

    vault.publish(on_step=start)
    writer.join(30)
    assert seen_blocked == [True]
    vault.committed += appended
    assert len(appended) == 1
    vault.assert_usable()


# -- candidates ----------------------------------------------------------------


SENT = "remember/sent.md\n"


def _ledger(path: Path, *arguments: str) -> int:
    return int(fvp.main(["ledger", str(path), *arguments]))


@pytest.mark.parametrize(
    "damaged",
    ["remember/part", "pending remember/a.md", "part\n", "\n", "pending \n", "remember/\n"],
)
@pytest.mark.parametrize("command", ["pending", "begin", "sent", "record"])
def test_damaged_ledger_is_refused_and_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damaged: str, command: str
) -> None:
    ledger = tmp_path / "ledger.txt"
    ledger.write_text(SENT + damaged, encoding="utf-8")
    (tmp_path / "remember").mkdir()
    (tmp_path / "remember" / "x.md").write_text("x")
    arguments = {
        "pending": [],
        "begin": ["remember", str(tmp_path / "remember"), ".md"],
        "sent": ["remember"],
        "record": [str(tmp_path)],
    }[command]
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"x.md\n")))
    assert _ledger(ledger, command, *arguments) == 6
    assert ledger.read_text(encoding="utf-8") == SENT + damaged


@pytest.mark.parametrize("fault", ["fsync", "replace", "write"])
def test_ledger_write_that_fails_keeps_the_old_ledger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    """A full disk may cost the update, never a record that was already there."""

    ledger = tmp_path / "ledger.txt"
    ledger.write_text(SENT, encoding="utf-8")
    (tmp_path / "x.md").write_text("x")

    def full(*args: Any) -> None:
        raise OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))

    with monkeypatch.context() as patch:
        if fault == "write":  # what a full disk leaves: a part of the new file
            (tmp_path / "ledger.txt.tmp").mkdir()
        else:
            patch.setattr(fvp.os, fault, full)
        assert _ledger(ledger, "begin", "remember", str(tmp_path), ".md") == 6
        assert ledger.read_text(encoding="utf-8") == SENT


def test_ledger_takes_a_candidate_from_pending_to_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capfdbinary: pytest.CaptureFixture[bytes]
) -> None:
    ledger, local = tmp_path / "ledger.txt", tmp_path / "local"
    ledger.write_text(SENT, encoding="utf-8")
    local.mkdir()
    for name in ("sent.md", "a b.md", "\u5019\u9009\u2028.md", ".hidden.md", "other.json"):
        (local / name).write_text(name, encoding="utf-8")
    begin = ("begin", "remember", str(local), ".md")
    assert _ledger(ledger, *begin) == 0
    new = capfdbinary.readouterr().out
    assert new.decode().split("\n") == ["a b.md", "\u5019\u9009\u2028.md", ""]
    assert "pending remember/a b.md\n" in ledger.read_text(encoding="utf-8")
    assert _ledger(ledger, *begin) == 0
    assert capfdbinary.readouterr().out == b""  # pending is not offered again

    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"a b.md\n")))
    assert _ledger(ledger, "sent", "remember") == 0
    assert _ledger(ledger, "pending") == 0
    assert capfdbinary.readouterr().out.decode() == "remember/\u5019\u9009\u2028.md\n"

    pulled = tmp_path / "pulled"
    (pulled / "remember").mkdir(parents=True)
    (pulled / "remember" / "\u5019\u9009\u2028.md").write_text("it did arrive")
    (pulled / "remember" / "theirs.md").write_text("theirs")
    assert _ledger(ledger, "record", str(pulled)) == 0
    assert capfdbinary.readouterr().out == b""
    text = ledger.read_text(encoding="utf-8")
    assert "pending" not in text and "remember/theirs.md\n" in text


def test_pending_candidate_is_not_deleted_from_the_live_vault(vault: Vault, tmp_path: Path) -> None:
    """It may never have arrived, and then the local file is the only copy."""

    ledger = tmp_path / "ledger.txt"
    ledger.write_text(SENT + "pending remember/unsure.md\n", encoding="utf-8")
    remember = vault.root / "_candidates" / "remember"
    remember.mkdir(parents=True)
    for name in ("sent.md", "unsure.md"):
        (remember / name).write_text(name, encoding="utf-8")
    stage(vault.next, NEW)
    (vault.next / "_candidates").mkdir()
    fvp.publish(vault.root, vault.next, vault.state, forwarded=ledger)
    assert {path.name for path in remember.iterdir()} == {"unsure.md"}


def test_candidate_staged_during_the_publish_is_kept(vault: Vault, tmp_path: Path) -> None:
    ledger = tmp_path / "ledger.txt"
    ledger.write_text("remember/sent.md\nremember/../../vault.yaml\n", encoding="utf-8")
    remember = vault.root / "_candidates" / "remember"
    remember.mkdir(parents=True)
    (remember / "sent.md").write_text("sent", encoding="utf-8")
    stage(vault.next, NEW)
    (vault.next / "_candidates" / "remember").mkdir(parents=True)
    (vault.next / "_candidates" / "remember" / "authority.md").write_text("a", encoding="utf-8")

    def late(step: str) -> None:
        if step == "committed":
            (remember / "late.md").write_text("late", encoding="utf-8")

    fvp.publish(vault.root, vault.next, vault.state, forwarded=ledger, on_step=late)
    assert {path.name for path in remember.iterdir()} == {"late.md", "authority.md"}
    assert (vault.root / "vault.yaml").is_file()
    manifest = json.loads((vault.state / "authority-candidates.json").read_text(encoding="utf-8"))
    assert manifest == ["remember/authority.md"]
    vault.assert_usable()

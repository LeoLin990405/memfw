#!/usr/bin/env python3
"""Publish derived content into a fixed local vault root, keeping its event chain.

``fleet-vault-sync.sh`` used to replace the whole vault directory with a derived
view whose event log is valid but empty, so every sync reset the local chain.
Here the root, ``.memfw.lock``, ``events.*`` and ``.log/`` never move. Only the
names in ``CONTENT`` are replaced and the caches in ``CACHES`` retired, under
the vault lock every memfw writer takes.

    checkpoint VAULT --out FILE       record the committed chain (count, head, digest)
    verify VAULT --against FILE       exit 10 unless that chain is still a prefix
    publish VAULT STAGED STATE_DIR    replace the content, or change nothing
    recover VAULT STATE_DIR           undo a publish that was killed half-way
    start VAULT STATE_DIR             before a sync: recover, check, record the chain
    finish VAULT STATE_DIR --started CHECKPOINT --published CHECKPOINT
                                      after a sync: check the chain against every record
                                      and against what ``start`` and ``publish`` printed,
                                      then record it and drop the records it covers
    count DIRECTORY                   number of memories in it; 0 only if it is absent
    ledger FILE ACTION ...            the candidates that were sent, see ``_read_ledger``

A replacement of several names is not atomic. ``STATE_DIR/journal.json`` is
written before the first rename and the old content is kept until the commit
record, so a crash before that point is rolled back. Once the record is visible
nothing is rolled back; ``recover`` finishes the bookkeeping instead, after it
has checked the directory and the history. Events are never rolled back. A
reader that takes no lock can see new and old content mixed during the renames;
see ``_replace``.

The journal, ``checkpoint.json``, ``sync-start.json`` and ``published.json`` (left
by a ``finish`` that failed) are all evidence that events existed. None is
removed before the chain on disk contains its events and ``checkpoint.json``
covers them too, and none is replaced by a record of fewer events. One that cannot
be read is never taken for one that is not there.

``start`` and ``publish`` print the checkpoint they checked (``null`` without a
vault). The caller keeps it in memory and passes it on, so that no later step has
to trust a file that may have been replaced in between.

Exit status: 0 done, 10 history missing or unverifiable, 11 not published (the
old content is live, or the journal is kept and ``recover`` must finish), 12
vault lock not acquired in time, 13 published but the follow-up (checkpoint,
pruning, candidates) failed; the next sync repeats it. From ``start`` and
``recover`` 13 is about an earlier publish that they could not finish recording.
``ledger`` has only 0 and 6: the ledger is damaged, or was not read or written.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import os
import re
import shutil
import sys
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from memfw.core.errors import MemfwError
from memfw.core.repository import Repository
from memfw.runtime.index import is_search_index_fresh
from memfw.storage.transactions import bounded_lock_wait

GENESIS = "0" * 64
INDEX = "index.sqlite3"
#: Everything a publish may replace. The index is placed last.
CONTENT = ("memories", "concepts", "vault.yaml", INDEX)
#: Derived from the previous content; memfw rebuilds them on demand. A SQLite
#: sidecar must go with its database, or it would be replayed onto the new one.
CACHES = (
    *(f"{INDEX}{suffix}" for suffix in ("-wal", "-shm", "-journal")),
    ".memory-hybrid.manifest.json",
    *(
        f"{name}{suffix}"
        for name in (".memory-hybrid.sqlite", ".memory-entities.sqlite")
        for suffix in ("", "-wal", "-shm", "-journal")
    ),
)
#: Old generations kept under ``STATE_DIR/rollback`` (the former ``.prev``).
KEEP_GENERATIONS = 2
_GENERATION = re.compile(r"\d{8}T\d{12}Z")


class ContinuityError(Exception):
    """The committed history is missing, forked, or cannot be verified."""


class PublishError(Exception):
    """Nothing was published."""


class FollowUpError(Exception):
    """The content was published; a repeatable step after the commit failed."""


class LedgerError(ValueError):
    """The forwarding ledger is damaged, or could not be read or written."""


@dataclass(frozen=True)
class Checkpoint:
    """The committed chain at one instant. ``digest`` covers every event hash."""

    event_count: int
    last_hash: str
    digest: str

    @classmethod
    def of(cls, chain: Sequence[str]) -> Checkpoint:
        digest = hashlib.sha256("\n".join(chain).encode("ascii")).hexdigest()
        return cls(len(chain), chain[-1] if chain else GENESIS, digest)

    @classmethod
    def load(cls, path: Path) -> Checkpoint:
        try:
            return cls.parse(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise ContinuityError(f"unreadable checkpoint {path}: {exc}") from exc

    @classmethod
    def parse(cls, raw: Any) -> Checkpoint:
        count, head, digest = raw["event_count"], raw["last_hash"], raw["digest"]
        if (
            type(count) is not int
            or count < 0
            or not all(isinstance(x, str) for x in (head, digest))
        ):
            raise ValueError("invalid checkpoint")
        return cls(count, head, digest)

    def require_prefix_of(self, chain: Sequence[str]) -> None:
        """A valid chain with more events is not enough: these events must lead it."""

        if len(chain) < self.event_count:
            raise ContinuityError(f"history lost: {self.event_count} events -> {len(chain)}")
        if Checkpoint.of(chain[: self.event_count]) != self:
            raise ContinuityError(f"history forked within the first {self.event_count} events")


# -- absent or unreadable ------------------------------------------------------


def _present(path: Path) -> bool:
    """Whether ``path`` is there, a dangling link included.

    ``exists`` and ``lexists`` also answer False for an I/O or permission error.
    Here only a missing entry is absent; any other error is raised.
    """

    try:
        os.lstat(path)
    except FileNotFoundError:
        return False
    return True


def _recorded(path: Path) -> bool:
    """``_present`` for whatever tells about the history: doubt stops the sync."""

    try:
        return _present(path)
    except OSError as exc:
        raise ContinuityError(f"cannot tell whether {path} exists: {exc}") from exc


# -- reading the chain ---------------------------------------------------------


def _chain(repository: Repository) -> list[str]:
    """Every committed event hash, archived segments included; read-only.

    memfw checks the hashes and links. An absent anchor reads as an empty log
    there, so this also requires the anchors and compares them with the chain.
    """

    root = repository.root
    for name in (".pending.json", ".event-append.pending.json"):
        if _recorded(root / name):
            raise ContinuityError(f"unfinished transaction {name}; run `memfw recover`")
    try:
        state = json.loads(repository.event_state_path.read_text(encoding="utf-8"))
        size = repository.events_path.stat().st_size
        catalog = repository.log_catalog_path
        catalog_hash = hashlib.sha256(catalog.read_bytes() if catalog.exists() else b"").hexdigest()
        chain = [event.event_hash for event in repository.events()]
    except (OSError, ValueError, MemfwError) as exc:
        raise ContinuityError(f"event chain cannot be verified: {exc}") from exc
    expected = {
        "event_count": len(chain),
        "last_hash": chain[-1] if chain else GENESIS,
        "offset": size,
        "catalog_hash": catalog_hash,
    }
    if not isinstance(state, dict) or any(state.get(k) != v for k, v in expected.items()):
        raise ContinuityError("events.state.json does not match the event chain")
    return chain


@contextlib.contextmanager
def _locked(repository: Repository, timeout: float) -> Iterator[None]:
    with bounded_lock_wait(time.monotonic() + timeout), repository._locked():
        yield


def read_chain(vault: Path, *, timeout: float = 30.0) -> list[str]:
    """The verified chain of ``vault``. Creates no file in it."""

    if not vault.is_dir():
        raise ContinuityError(f"no vault at {vault}")
    repository = Repository(vault)
    if not (vault / ".memfw.lock").is_file():  # a copy no writer has opened
        return _chain(repository)
    with _locked(repository, timeout):
        return _chain(repository)


# -- small file helpers --------------------------------------------------------


def _write_json(path: Path, value: Any) -> None:
    _write_file(path, json.dumps(value, sort_keys=True).encode("utf-8"))


def _write_file(path: Path, data: bytes) -> None:
    """All of ``data`` or the old file, whenever this stops."""

    temporary = path.with_name(f"{path.name}.tmp")
    with temporary.open("wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)
    _sync_directory(path.parent)


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


# -- publish and roll back -----------------------------------------------------


def _check_staged(vault: Path, staged: Path, state_dir: Path) -> None:
    for name in CONTENT:
        path = staged / name
        wanted = path.is_file() if "." in name else path.is_dir()
        if path.is_symlink() or not wanted:
            raise PublishError(f"staged content has no usable {name}")
    if not any((staged / "memories").glob("*.md")):
        raise PublishError("staged content has no memories")
    repository = Repository(staged)
    try:
        repository.read_config()
    except MemfwError as exc:
        raise PublishError(f"staged vault.yaml is invalid: {exc}") from exc
    if not is_search_index_fresh(repository):
        raise PublishError("staged index does not match the staged memories")
    if len({path.stat().st_dev for path in (vault.parent, staged, state_dir)}) != 1:
        raise PublishError("staging, state and vault must share one filesystem")


def _save_files(vault: Path, backup: Path) -> None:
    """Back up the plain files before any content moves.

    After a crash another process may rebuild the index from half-published
    content; recovery must then already hold the old one. Both files are only
    ever replaced, never written in place, so a link keeps the old bytes.
    """

    for name in CONTENT:
        live = vault / name
        if live.is_file() and not live.is_symlink():
            os.link(live, backup / name)


def _replace(vault: Path, staged: Path, backup: Path, name: str) -> None:
    """Swap one name in. A file has no gap; a directory is absent between two renames."""

    live = vault / name
    if _present(live) and not _present(backup / name):
        os.rename(live, backup / name)
    os.replace(staged / name, live)


def _roll_back(vault: Path, state_dir: Path, journal: dict[str, Any]) -> None:
    """Put the old content back. Safe to repeat after a crash at any point.

    Each name is decided from what is in the backup, never from the staging
    directory (the next sync wipes that). Whatever else is live is set aside,
    not deleted: another process may have created it after a crash. The journal
    stays; only ``_settle`` may drop it.
    """

    backup = state_dir / "rollback" / journal["generation"]
    discarded = backup / "discarded"
    for name in (*CACHES, *CONTENT):
        live, old = vault / name, backup / name
        saved = _present(old)
        if _present(live) and (saved or name not in journal["had"]):
            discarded.mkdir(exist_ok=True)
            os.rename(live, discarded / f"{time.time_ns()}-{name}")
        if saved:
            os.rename(old, live)
    _sync_directory(vault)


def _load_journal(path: Path) -> dict[str, Any]:
    """An unusable journal is unusable evidence, so it is a ``ContinuityError``."""

    try:
        journal = json.loads(path.read_text(encoding="utf-8"))
        valid = (
            journal["phase"] in ("publishing", "committed")
            and _GENERATION.fullmatch(journal["generation"])
            and isinstance(journal["had"], list)
            and Checkpoint.parse(journal["kept"])
        )
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ContinuityError(f"unreadable publish journal {path}: {exc}") from exc
    if not valid:
        raise ContinuityError(f"invalid publish journal {path}")
    return dict(journal)


def _require_published(vault: Path, state_dir: Path, journal: dict[str, Any]) -> None:
    """The directory must look the way the commit record says it does.

    Undoing any name takes it out of the vault or out of the backup, so both
    being in place shows that no rollback touched it. The bytes are not
    compared: other processes may have written since the commit.
    """

    backup = state_dir / "rollback" / journal["generation"]
    for name in CONTENT:
        live = vault / name
        if live.is_symlink() or not (live.is_file() if "." in name else live.is_dir()):
            raise PublishError(f"the journal says committed, but {name} is not in the vault")
    for name in journal["had"]:
        if not _present(backup / name):
            raise PublishError(f"the journal says committed, but the old {name} left {backup}")


def _record_checkpoint(state_dir: Path, kept: Checkpoint, chain: Sequence[str]) -> None:
    """Store ``kept`` unless a checkpoint of more events of ``chain`` is there."""

    path = state_dir / "checkpoint.json"
    if _recorded(path):
        known = Checkpoint.load(path)
        known.require_prefix_of(chain)
        if known.event_count > kept.event_count:
            return
    _write_json(path, asdict(kept))


def _known(path: Path) -> Checkpoint | None:
    return Checkpoint.load(path) if _recorded(path) else None


def _hand_on(path: Path, record: Checkpoint) -> None:
    """Leave ``record`` to the next sync, unless ``path`` holds one of more events.

    Without the chain nobody can tell whether the longer record contains the other,
    so the one that is not kept is printed. A record that cannot be read stays where
    it is: it stops the next sync by itself.
    """

    dropped: Checkpoint | None = record
    try:
        known = _known(path)
        if known == record:
            return
        if known is None or known.event_count < record.event_count:
            _write_json(path, asdict(record))
            dropped = known
    except (OSError, ContinuityError) as exc:
        print(f"{path.name} was not updated: {exc}", file=sys.stderr)
    if dropped is not None:
        print(f"{path.name} does not hold this record, keep it: {dropped}", file=sys.stderr)


@contextlib.contextmanager
def _handing_on(state_dir: Path, records: dict[str, Checkpoint | None]) -> Iterator[None]:
    """If the step fails, save what the caller has in memory: it dies with this sync."""

    try:
        yield
    except Exception:
        for name, record in records.items():
            if record is not None:
                _hand_on(state_dir / name, record)
        raise


def _evidence(state_dir: Path) -> list[Checkpoint]:
    """Every checkpoint an earlier sync left, a sync that did not finish included."""

    names = ("checkpoint.json", "sync-start.json", "published.json")
    known = (_known(state_dir / name) for name in names)
    return [checkpoint for checkpoint in known if checkpoint is not None]


def _settle(vault: Path, state_dir: Path, journal: dict[str, Any]) -> None:
    """Drop the journal, once the chain and ``checkpoint.json`` both cover ``kept``.

    Any failure keeps the journal: it may be the only record of those events.
    """

    kept, chain = Checkpoint.parse(journal["kept"]), _chain(Repository(vault))
    for checkpoint in (kept, *_evidence(state_dir)):
        checkpoint.require_prefix_of(chain)
    _record_checkpoint(state_dir, kept, chain)
    (state_dir / "journal.json").unlink()


def _recover_locked(vault: Path, state_dir: Path) -> str:
    path = state_dir / "journal.json"
    if not _recorded(path):
        if known := _evidence(state_dir):
            chain = _chain(Repository(vault))
            for checkpoint in known:
                checkpoint.require_prefix_of(chain)
        return "nothing to recover"
    journal = _load_journal(path)
    if journal["phase"] == "publishing":
        # The old content comes back even if the history check then fails.
        _roll_back(vault, state_dir, journal)
        _settle(vault, state_dir, journal)
        return "rolled back an interrupted publish"
    _require_published(vault, state_dir, journal)
    try:
        _settle(vault, state_dir, journal)
    except OSError as exc:
        raise FollowUpError(f"an earlier publish is live, but not recorded: {exc}") from exc
    return "finished recording a committed publish"


def recover(vault: Path, state_dir: Path, *, timeout: float = 30.0) -> str:
    """Finish or undo what a killed publish left; refuse if known events are gone."""

    if not _recorded(state_dir / "journal.json") and not _evidence(state_dir):
        return "nothing to recover"
    if not vault.is_dir():
        raise PublishError(f"no vault at {vault}")
    with _locked(Repository(vault), timeout):
        return _recover_locked(vault, state_dir)


def _require_never_published(vault: Path, state_dir: Path) -> None:
    """A vault that is not there is a first install only if nothing says otherwise."""

    for checkpoint in _evidence(state_dir):
        checkpoint.require_prefix_of([])
    journal = state_dir / "journal.json"
    if _recorded(journal):
        raise ContinuityError(f"the vault is gone, but {journal} is still open")


def start(
    vault: Path, state_dir: Path, *, require_nonzero: bool = False, timeout: float = 30.0
) -> Checkpoint | None:
    """Before a sync pulls or sends anything: recover, check, record the chain.

    One lock covers all three, and ``sync-start.json`` is written only after the
    chain has passed every older record, so a forked chain never becomes the
    baseline. Without a vault there is nothing to record and the result is None.
    """

    if not _recorded(vault):
        _require_never_published(vault, state_dir)
        if require_nonzero:
            raise ContinuityError("there is no vault yet, so no history to keep")
        return None
    if not vault.is_dir():  # taking the lock would create what a dangling link points to
        raise ContinuityError(f"{vault} is not a readable directory")
    if vault.is_symlink():  # ``publish`` would refuse it, but only after the remote calls
        raise PublishError("the vault root must not be a symlink")
    with _locked(Repository(vault), timeout):
        _recover_locked(vault, state_dir)
        now = Checkpoint.of(_chain(Repository(vault)))
        if require_nonzero and not now.event_count:
            raise ContinuityError("the vault holds no events, so the sync would prove nothing")
        _write_json(state_dir / "sync-start.json", asdict(now))
    return now


def finish(
    vault: Path,
    state_dir: Path,
    published: Checkpoint,
    started: Checkpoint | None,
    *,
    require_nonzero: bool = False,
    timeout: float = 30.0,
) -> Checkpoint:
    """After a sync: the chain must still contain every event the sync has seen.

    ``started`` and ``published`` are what ``start`` and ``publish`` returned. The
    caller has kept them in memory, so they do not depend on the files that are
    checked here. ``checkpoint.json`` must cover every other record even if the
    chain is whole: it was written by the publish, so a weaker one was put back.

    The chain may have grown since the publish. All of it has been read here, so
    all of it becomes ``checkpoint.json``; otherwise nothing would miss the new
    events later. Only then are the other records dropped, under the same lock.
    Each record is read once: the one that was checked is the one that counts.
    """

    if not vault.is_dir():
        raise ContinuityError(f"no vault at {vault}")
    repository = Repository(vault)
    checkpoint_path, start_path, published_path = (
        state_dir / name for name in ("checkpoint.json", "sync-start.json", "published.json")
    )
    with _locked(repository, timeout):
        latest = _known(checkpoint_path)
        if latest is None:
            raise ContinuityError("there is no checkpoint.json, so nothing shows what was kept")
        seen = [published, *(x for x in (started, _known(start_path)) if x is not None)]
        if require_nonzero and not all(checkpoint.event_count for checkpoint in (latest, *seen)):
            raise ContinuityError("a record of this sync holds no events, so it proves nothing")
        earlier = _known(published_path)  # of a sync that failed; it may well hold no events
        if earlier is not None:
            seen.append(earlier)
        chain = _chain(repository)
        for checkpoint in (latest, *seen):
            checkpoint.require_prefix_of(chain)
        # All are prefixes of one chain, so the one with the most events covers the others.
        needed = max(checkpoint.event_count for checkpoint in seen)
        if latest.event_count < needed:
            raise ContinuityError(
                f"checkpoint.json fell back: {needed} events -> {latest.event_count}"
            )
        now = Checkpoint.of(chain)
        try:
            _write_json(checkpoint_path, asdict(now))
            start_path.unlink(missing_ok=True)
            published_path.unlink(missing_ok=True)
        except OSError as exc:
            raise FollowUpError(f"published, but the last check is not recorded: {exc}") from exc
    return now


def publish(
    vault: Path,
    staged: Path,
    state_dir: Path,
    *,
    since: Checkpoint | None = None,
    forwarded: Path | None = None,
    timeout: float = 30.0,
    on_step: Callable[[str], None] = lambda step: None,
) -> Checkpoint:
    """Replace the derived content of ``vault``; return the chain it kept.

    ``since`` is a checkpoint from before the sync began. ``on_step`` lets the
    tests stop at each point where a crash would leave a different state.
    """

    state_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    _check_staged(vault, staged, state_dir)
    journal_path = state_dir / "journal.json"
    if vault.is_symlink():
        raise PublishError("the vault root must not be a symlink")
    if not _recorded(vault):
        _require_never_published(vault, state_dir)
        if since is not None:
            since.require_prefix_of([])
        _create(vault, state_dir)

    repository = Repository(vault)
    with _locked(repository, timeout):
        try:
            _recover_locked(vault, state_dir)  # checks every record in state_dir as well
        except FollowUpError as exc:  # the earlier content is live, ``staged`` is not
            raise PublishError(f"not published: {exc}") from exc
        chain = _chain(repository)
        if since is not None:
            since.require_prefix_of(chain)
        kept = Checkpoint.of(chain)
        identity = _identity(vault)
        generation = datetime.now(UTC).strftime("%Y%m%dT%H%M%S%fZ")
        backup = state_dir / "rollback" / generation
        backup.mkdir(mode=0o700, parents=True)
        journal = {
            "generation": generation,
            "phase": "publishing",
            "had": [name for name in (*CACHES, *CONTENT) if _present(vault / name)],
            "kept": asdict(kept),
        }
        _write_json(journal_path, journal)
        try:
            on_step("journaled")
            for name in CACHES:
                if name in journal["had"]:
                    os.rename(vault / name, backup / name)
            _save_files(vault, backup)
            on_step("saved")
            for name in CONTENT:
                _replace(vault, staged, backup, name)
                on_step(name)
            if _identity(vault) != identity:
                raise ContinuityError("the vault root or its lock file was replaced")
            if _chain(repository) != chain:
                raise ContinuityError("the event chain changed while the vault was locked")
            if not is_search_index_fresh(repository):
                raise PublishError("published index does not match the published memories")
            _sync_directory(backup)
            _sync_directory(vault)
            on_step("verified")
            _write_json(journal_path, {**journal, "phase": "committed"})
        except BaseException as exc:
            # The journal on disk decides, as it will for ``recover``: the write
            # can fail after the commit record has already replaced the old one.
            if _load_journal(journal_path)["phase"] == "committed":
                raise FollowUpError(f"published, but the commit is not synced: {exc}") from exc
            _roll_back(vault, state_dir, journal)
            _settle(vault, state_dir, journal)
            raise
        on_step("committed")
        try:
            _settle(vault, state_dir, journal)
            _prune(state_dir / "rollback")
        except OSError as exc:
            raise FollowUpError(f"published, but not recorded: {exc}") from exc
    try:
        _merge_candidates(vault, staged, state_dir, forwarded)
    except (OSError, ValueError) as exc:
        raise FollowUpError(f"published, but candidates were not merged: {exc}") from exc
    return kept


def _create(vault: Path, state_dir: Path) -> None:
    """Make an empty vault appear at ``vault`` complete, or not at all.

    A root without its event files is refused as lost history, so a kill during
    ``init`` in place would block every later sync.
    """

    new = state_dir / "new-vault"  # one name: the next run clears what a kill left
    if new.exists():
        shutil.rmtree(new)
    new.mkdir(mode=0o700)
    Repository(new).init()
    _sync_directory(new)
    os.rename(new, vault)
    _sync_directory(vault.parent)


def _identity(vault: Path) -> tuple[int, int]:
    return vault.stat().st_ino, (vault / ".memfw.lock").stat().st_ino


def _prune(rollback: Path) -> None:
    generations = sorted(p for p in rollback.iterdir() if _GENERATION.fullmatch(p.name))
    for path in generations[:-KEEP_GENERATIONS]:
        shutil.rmtree(path)


def count_memories(directory: Path) -> int:
    """The memory files in ``directory``: 0 if it is absent, an error if it is unreadable."""

    if not _present(directory):
        return 0
    with os.scandir(directory) as entries:
        return sum(
            entry.name.endswith(".md") and entry.is_file(follow_symlinks=False) for entry in entries
        )


# -- candidates ----------------------------------------------------------------

#: Local directory of the candidates that are forwarded -> directory at the authority.
FORWARDED = {"remember": "remember", "proposals": "proposals-memfw"}
_PENDING = "pending "


def _read_ledger(path: Path) -> dict[str, bool]:
    """The forwarding ledger: ``remember/<file>`` or ``proposals/<file>`` -> still pending?

    The file name is the identity of a candidate. ``pending <entry>`` is written
    before the candidate is sent, ``<entry>`` once it is known to have been at
    the authority. In between nobody can tell whether it arrived. A record
    without its newline was cut off, and one appended to it would be lost.
    """

    try:
        text = path.read_bytes().decode("utf-8", "surrogateescape")
    except OSError as exc:
        raise LedgerError(f"cannot read {path}: {exc}") from exc
    *lines, rest = text.split("\n")
    if rest:
        raise LedgerError(f"the last record of {path} is incomplete: {rest!r}")
    entries: dict[str, bool] = {}
    for number, line in enumerate(lines, 1):
        entry = line.removeprefix(_PENDING)
        directory, _, name = entry.partition("/")
        if directory not in FORWARDED or not name:
            raise LedgerError(f"line {number} of {path} is not a record: {line!r}")
        entries[entry] = line.startswith(_PENDING) and entries.get(entry, True)
    return entries


def _write_ledger(path: Path, entries: dict[str, bool]) -> None:
    if any("\n" in entry for entry in entries):
        raise LedgerError("a candidate has a line break in its name")
    text = "".join(f"{_PENDING if wait else ''}{entry}\n" for entry, wait in entries.items())
    try:
        _write_file(path, text.encode("utf-8", "surrogateescape"))
    except OSError as exc:
        raise LedgerError(f"cannot write {path}: {exc}") from exc


def _still_pending(entries: dict[str, bool]) -> list[str]:
    return sorted(entry for entry, pending in entries.items() if pending)


def begin_forwarding(ledger: Path, kind: str, directory: Path, suffix: str) -> list[str]:
    """Record every new candidate in ``directory`` as pending; only then may it be sent."""

    entries = _read_ledger(ledger)
    try:
        names = sorted(
            entry.name
            for entry in os.scandir(directory)
            if entry.name.endswith(suffix) and not entry.name.startswith(".") and entry.is_file()
        )
    except OSError as exc:
        raise LedgerError(f"cannot list {directory}: {exc}") from exc
    new = [name for name in names if f"{kind}/{name}" not in entries]
    if new:
        _write_ledger(ledger, entries | {f"{kind}/{name}": True for name in new})
    return new


def confirm_forwarding(ledger: Path, kind: str, names: Iterable[str]) -> None:
    """The transport reported success for ``names``."""

    _write_ledger(ledger, _read_ledger(ledger) | {f"{kind}/{name}": False for name in names})


def record_authority(ledger: Path, pulled: Path) -> list[str]:
    """Record what the authority holds, from a copy of its ``_candidates``.

    A pending candidate that is there did arrive. One that is not there may have
    arrived and been consumed, so it stays pending; those are returned.
    """

    entries = _read_ledger(ledger)

    def fail(error: OSError) -> None:
        raise error

    try:
        remember = pulled / "remember"
        for directory, _, names in os.walk(remember, onerror=fail) if _present(remember) else ():
            for name in names:
                path = Path(directory, name)
                if path.is_file() and not path.is_symlink():
                    entries[path.relative_to(pulled).as_posix()] = False
        for entry in _still_pending(entries):
            kind, _, name = entry.partition("/")
            if _present(pulled / FORWARDED[kind] / name):
                entries[entry] = False
    except OSError as exc:
        raise LedgerError(f"cannot list {pulled}: {exc}") from exc
    if entries != _read_ledger(ledger):
        _write_ledger(ledger, entries)
    return _still_pending(entries)


def _files(root: Path) -> set[str]:
    return {
        path.relative_to(root).as_posix()
        for path in root.rglob("*")
        if path.is_file() and not path.is_symlink()
    }


def _merge_candidates(vault: Path, staged: Path, state_dir: Path, forwarded: Path | None) -> None:
    """Mirror the authority's ``_candidates`` without dropping local-only files.

    memfw stages candidates without the vault lock, so the directory is merged
    file by file. A live file is deleted only if the authority is known to have
    had it (the previous mirror, or the forwarding ledger) and no longer does.
    Dreams are local and never deleted. Each step can be repeated.
    """

    source, target = staged / "_candidates", vault / "_candidates"
    if not source.is_dir():
        return
    manifest = state_dir / "authority-candidates.json"
    current = _files(source)
    previous = set(json.loads(manifest.read_text("utf-8"))) if manifest.exists() else set()
    _write_json(manifest, sorted(previous | current))
    for name in sorted(current):
        origin, live = source / name, target / name
        if live.is_file() and live.read_bytes() == origin.read_bytes():
            continue
        live.parent.mkdir(parents=True, exist_ok=True)
        temporary = live.with_name(f".{live.name}.sync.tmp")
        shutil.copy2(origin, temporary)
        os.replace(temporary, live)
    if forwarded is not None and forwarded.exists():
        # A pending one may never have arrived, so the live file may be the only copy.
        previous |= {entry for entry, pending in _read_ledger(forwarded).items() if not pending}
    for name in previous - current:
        if not name.startswith("dream/") and ".." not in Path(name).parts:
            (target / name).unlink(missing_ok=True)
    _write_json(manifest, sorted(current))


# -- command line --------------------------------------------------------------


def _ledger_command(args: argparse.Namespace) -> None:
    names: list[str] = []
    if args.action == "pending":
        names = _still_pending(_read_ledger(args.ledger))
    elif args.action == "begin":
        names = begin_forwarding(args.ledger, args.kind, args.directory, args.suffix)
    elif args.action == "sent":
        lines = sys.stdin.buffer.read().decode("utf-8", "surrogateescape").split("\n")
        confirm_forwarding(args.ledger, args.kind, filter(None, lines))
    else:
        names = record_authority(args.ledger, args.pulled)
    sys.stdout.flush()
    for name in names:  # bytes, because the locale may not be able to encode the name
        sys.stdout.buffer.write(name.encode("utf-8", "surrogateescape") + b"\n")
    sys.stdout.buffer.flush()


def _argument(option: str, text: str) -> Checkpoint | None:
    """A checkpoint that an earlier command printed; None for the ``null`` of ``start``."""

    try:
        raw = json.loads(text)
        return None if raw is None else Checkpoint.parse(raw)
    except (ValueError, TypeError, KeyError) as exc:
        raise ContinuityError(f"unusable {option}: {exc!r}") from exc


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("checkpoint", "verify", "publish", "recover", "start", "finish"):
        command = commands.add_parser(name)
        command.add_argument("vault", type=Path)
        command.add_argument("--timeout", type=float, default=30.0, help="lock wait in seconds")
        if name == "checkpoint":
            command.add_argument("--out", type=Path, required=True)
        elif name == "verify":
            command.add_argument("--against", type=Path, required=True)
            command.add_argument("--require-nonzero", action="store_true")
        else:
            if name == "publish":
                command.add_argument("staged", type=Path)
                command.add_argument("--started", default="null", help="the output of start")
                command.add_argument("--forwarded", type=Path, help="candidate forwarding ledger")
            command.add_argument("state_dir", type=Path)
            if name in ("start", "finish"):
                command.add_argument("--require-nonzero", action="store_true")
            if name == "finish":
                command.add_argument("--started", required=True, help="the output of start")
                command.add_argument("--published", required=True, help="the output of publish")
    commands.add_parser("count").add_argument("directory", type=Path)
    ledger = commands.add_parser("ledger")
    ledger.add_argument("ledger", type=Path)
    actions = ledger.add_subparsers(dest="action", required=True)
    actions.add_parser("pending", help="print what may or may not have arrived")
    begin = actions.add_parser("begin", help="record new candidates as pending and print them")
    sent = actions.add_parser("sent", help="the names on stdin have arrived")
    for action in (begin, sent):
        action.add_argument("kind", choices=FORWARDED)
    begin.add_argument("directory", type=Path)
    begin.add_argument("suffix")
    record = actions.add_parser("record", help="record a copy of the authority's candidates")
    record.add_argument("pulled", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "recover":
            print(recover(args.vault, args.state_dir, timeout=args.timeout))
        elif args.command == "start":
            now = start(
                args.vault,
                args.state_dir,
                require_nonzero=args.require_nonzero,
                timeout=args.timeout,
            )
            print(json.dumps(asdict(now) if now else None, sort_keys=True))  # for ``--started``
        elif args.command == "finish":
            started = _argument("--started", args.started)
            published = _argument("--published", args.published)
            if published is None:
                raise ContinuityError("unusable --published: a publish always keeps a chain")
            with _handing_on(
                args.state_dir, {"published.json": published, "sync-start.json": started}
            ):
                kept = finish(
                    args.vault,
                    args.state_dir,
                    published,
                    started,
                    require_nonzero=args.require_nonzero,
                    timeout=args.timeout,
                )
            print(f"kept {kept.event_count} events, head {kept.last_hash}")
        elif args.command == "count":
            print(count_memories(args.directory))
        elif args.command == "ledger":
            _ledger_command(args)
        elif args.command == "publish":
            started = _argument("--started", args.started)
            with _handing_on(args.state_dir, {"sync-start.json": started}):
                kept = publish(
                    args.vault,
                    args.staged,
                    args.state_dir,
                    since=started,
                    forwarded=args.forwarded,
                    timeout=args.timeout,
                )
            print(json.dumps(asdict(kept), sort_keys=True))  # for ``finish --published``
        elif args.command == "checkpoint":
            chain = read_chain(args.vault, timeout=args.timeout)
            if _recorded(args.out):  # an anchor is only ever replaced by a longer one
                Checkpoint.load(args.out).require_prefix_of(chain)
            kept = Checkpoint.of(chain)
            args.out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            _write_json(args.out, asdict(kept))
            print(f"{kept.event_count} events, head {kept.last_hash}")
        else:
            before = Checkpoint.load(args.against)
            if args.require_nonzero and not before.event_count:
                raise ContinuityError("the checkpoint holds no events, so it proves nothing")
            chain = read_chain(args.vault, timeout=args.timeout)
            before.require_prefix_of(chain)
            print(f"kept {before.event_count} events, {len(chain) - before.event_count} new")
    except LedgerError as exc:
        print(f"LEDGER: {exc}", file=sys.stderr)
        return 6
    except ContinuityError as exc:
        print(f"HISTORY: {exc}", file=sys.stderr)
        return 10
    except TimeoutError as exc:
        print(f"LOCK: {exc}", file=sys.stderr)
        return 12
    except FollowUpError as exc:
        print(f"FOLLOW-UP: {exc}", file=sys.stderr)
        return 13
    except (PublishError, MemfwError, OSError) as exc:
        print(f"PUBLISH: {exc}", file=sys.stderr)
        return 11
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

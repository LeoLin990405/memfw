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
                                      then record it and retire the records it contains
    resolve VAULT STATE_DIR --keep-observation ID --reason-file FILE
                                      a person accepts the chain on disk; the records that
                                      contradict it are void from then on, and stay
    count DIRECTORY                   number of memories in it; 0 only if it is absent
    ledger FILE ACTION ...            the candidates that were sent, see ``_read_ledger``
    protocol N                        print ``PROTOCOL``; exit 2 if it is not N

A replacement of several names is not atomic. ``STATE_DIR/journal.json`` is
written before the first rename and the old content is kept until the commit
record, so a crash before that point is rolled back. Once the record is visible
nothing is rolled back; ``recover`` finishes the bookkeeping instead, after it
has checked the directory and the history. Events are never rolled back. A
reader that takes no lock can see new and old content mixed during the renames;
see ``_replace``.

Whatever a command has read of the event chain is evidence that these events
existed. It goes into a new file in ``STATE_DIR/observations``, with every event
hash, before the command reports success or replaces anything. Such a file is never
changed. It moves on to ``archive`` only when a longer one is proven to start with
the same hashes. Every command holds all of them against the chain, and one that the
chain does not start with stops the sync: a higher count or a later time does not
make another chain the right one. It stays that way until the chain is back or a
person calls ``resolve``.

``checkpoint.json``, ``sync-start.json`` and ``published.json`` only show this, for
tools and for the version before, which had its evidence there. They may be lost, or
fail to be written. What they say is still checked, and one that cannot be read is
never taken for one that is not there.

All of it happens under ``STATE_DIR/lock``, which is taken before the vault lock and
held to the end of the command. The one exception is in ``_holding``: a command that
cannot get the lock adds what its caller passed on as a new file.

``start`` and ``publish`` print the checkpoint they checked (``null`` without a
vault). The caller keeps it in memory and passes it on, so that no later step has
to trust a file that may have been replaced in between.

Exit status: 0 done, 2 the call is wrong, 10 history missing, contradictory or
unverifiable, 11 not published (the old content is live, or the journal is kept and
``recover`` must finish), 12 a lock was not acquired in time, 13 published but the
follow-up (last check, checkpoint, pruning, candidates) failed; the next sync repeats
it. From ``start`` and ``recover`` 13 is about an earlier publish that they could not
finish recording. ``ledger`` has only 0 and 6: the ledger is damaged, or was not read
or written.
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import hashlib
import json
import os
import re
import shutil
import sys
import time
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from filelock import FileLock

from memfw.core.errors import MemfwError
from memfw.core.repository import Repository
from memfw.runtime.index import is_search_index_fresh
from memfw.storage.transactions import bounded_lock_wait

#: The sync script and this file must agree on the commands, on what they print and on the
#: layout of the state directory. They are installed, and rolled back, together.
PROTOCOL = 2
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

# The names in ``STATE_DIR``. The marker is written last, once the rest is in place.
MARKER, LOCK, JOURNAL = "protocol", "lock", "journal.json"
OBSERVATIONS, ARCHIVE, RESOLUTIONS, LEGACY = "observations", "archive", "resolutions", "legacy"
CHECKPOINT, START, PUBLISHED = "checkpoint.json", "sync-start.json", "published.json"
VIEWS = (CHECKPOINT, START, PUBLISHED)
#: Next to ``STATE_DIR``: the script holds it for a whole run, ``resolve`` for itself.
SYNC_LOCK = ".fleet-vault-sync.lock"
HANDOFF, IMPORT, REFUSED = "handoff", "legacy-import", "refused"
#: The kinds that may lack the event hashes: the command had only a checkpoint to go by.
CLAIMS = (HANDOFF, IMPORT)
#: Every kind of observation, and how far it was checked when it was made. A refused
#: chain contradicted the others: it is there for ``resolve``, and it binds nobody.
KINDS = {
    "start": "live-chain",
    "publish-observed": "live-chain",
    "finish-observed": "live-chain",
    "resolve-observed": "live-chain",
    HANDOFF: "unverified-against-live-chain",
    IMPORT: "unverified-against-live-chain",
    REFUSED: "contradicts-other-observations",
}


class ContinuityError(Exception):
    """The committed history is missing, forked, or cannot be verified."""


class PublishError(Exception):
    """Nothing was published."""


class FollowUpError(Exception):
    """The content was published; a repeatable step after the commit failed."""


class LedgerError(ValueError):
    """The forwarding ledger is damaged, or could not be read or written."""


class UsageError(Exception):
    """The call is wrong, and nothing was done for it."""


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
    """All of ``value`` or the old file, whenever this stops."""

    _place(path, json.dumps(value, sort_keys=True).encode("utf-8"), os.replace)


def _create_json(path: Path, value: Any) -> None:
    """A new file, complete or not at all. ``link`` fails if there is one; a rename would not."""

    _place(path, json.dumps(value, sort_keys=True).encode("utf-8"), os.link)


def _place(
    path: Path, data: bytes, put: Callable[[Path, Path], None], temporary: Path | None = None
) -> None:
    if temporary is None:  # a name that no other process has
        temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("xb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        put(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)
    _sync_directory(path.parent)


def _make_directory(path: Path, *, parents: bool = False) -> None:
    if not _present(path):
        path.mkdir(mode=0o700, parents=parents, exist_ok=True)
        _sync_directory(path.parent)


def _sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


# -- the evidence --------------------------------------------------------------


@contextlib.contextmanager
def _lock(path: Path, timeout: float) -> Iterator[None]:
    """``filelock`` raises a ``TimeoutError``, as the vault lock does."""

    with FileLock(str(path), timeout=timeout):
        yield


@dataclass(frozen=True)
class Observation:
    """One immutable file: a chain that a command has read, or a claim about one.

    ``chain`` is None if the command never saw the chain itself and only has the
    checkpoint its caller passed on.
    """

    path: Path
    kind: str
    run_id: str
    checkpoint: Checkpoint
    chain: tuple[str, ...] | None

    @property
    def id(self) -> str:
        return self.path.stem

    @classmethod
    def load(cls, path: Path) -> Observation:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            checkpoint, hashes = Checkpoint.parse(raw["checkpoint"]), raw["chain_hashes"]
            if raw["protocol"] != PROTOCOL or raw["kind"] not in KINDS:
                raise ValueError("unknown protocol or kind")
            if not isinstance(raw["run_id"], str):
                raise ValueError("invalid run_id")
            if hashes is None:
                if raw["kind"] not in CLAIMS:
                    raise ValueError("the event hashes are missing")
            elif not isinstance(hashes, list) or not all(isinstance(x, str) for x in hashes):
                raise ValueError("invalid event hashes")
            elif Checkpoint.of(hashes) != checkpoint:
                raise ValueError("the checkpoint does not match the event hashes")
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise ContinuityError(f"unreadable observation {path.stem}: {exc!r}") from exc
        chain = None if hashes is None else tuple(hashes)
        return cls(path, raw["kind"], raw["run_id"], checkpoint, chain)


def verify_prefix(observation: Observation, chain: Sequence[str]) -> None:
    """Every hash of ``observation``, in order, leads ``chain``; or ContinuityError.

    The count only makes the refusal quick. It never decides for a chain. A claim
    has no hashes; its digest covers all of them and is recomputed from ``chain``.
    """

    count = observation.checkpoint.event_count
    try:
        observation.checkpoint.require_prefix_of(chain)
        if observation.chain is not None and tuple(chain[:count]) != observation.chain:
            raise ContinuityError(f"history forked within the first {count} events")
    except ContinuityError as exc:
        raise ContinuityError(f"{exc} (observation {observation.id})") from exc


def _leads(checkpoint: Checkpoint, chain: Sequence[str] | None) -> bool:
    if chain is None:
        return False
    try:
        checkpoint.require_prefix_of(chain)
    except ContinuityError:
        return False
    return True


def _json_files(directory: Path) -> list[Path]:
    """The complete files in ``directory``; what a kill left of others starts with a dot."""

    if not _recorded(directory):
        return []
    try:
        names = os.listdir(directory)
    except OSError as exc:
        raise ContinuityError(f"cannot list {directory}: {exc}") from exc
    return [
        directory / name
        for name in sorted(names)
        if name.endswith(".json") and not name.startswith(".")
    ]


def _voided(state_dir: Path) -> set[str]:
    """The observations that a person has declared void. Exactly these, and no others."""

    ids: set[str] = set()
    for path in _json_files(state_dir / RESOLUTIONS):
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            valid = (
                raw["protocol"] == PROTOCOL
                and raw["resolution_id"] == path.stem
                and isinstance(raw["kept"], str)
                and isinstance(raw["reason_sha256"], str)
                and isinstance(raw["voided"], list)
                and all(isinstance(item, str) for item in raw["voided"])
                and raw["kept"] not in raw["voided"]
            )
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise ContinuityError(f"unreadable resolution {path.stem}: {exc!r}") from exc
        if not valid:
            raise ContinuityError(f"invalid resolution {path.stem}")
        ids.update(raw["voided"])
    return ids


def _observations(state_dir: Path) -> list[Observation]:
    """Everything in ``observations`` that is not void, the oldest first.

    ``archive`` is not read. What is there is a proven prefix of a record that is
    here, so without any record here somebody has taken the evidence away.
    """

    voided = _voided(state_dir)
    paths = _json_files(state_dir / OBSERVATIONS)
    if not paths and _json_files(state_dir / ARCHIVE):
        raise ContinuityError(f"the records in {state_dir / OBSERVATIONS} are gone")
    return [Observation.load(path) for path in paths if path.stem not in voided]


def _binding(state_dir: Path) -> list[Observation]:
    """The observations that the chain must contain."""

    return [record for record in _observations(state_dir) if record.kind != REFUSED]


def _append(
    state_dir: Path,
    kind: str,
    checkpoint: Checkpoint,
    chain: Sequence[str] | None,
    *,
    command: str,
    run_id: str | None = None,
    file: str | None = None,
) -> str:
    """Add one observation. No existing file is changed, so this is safe without the lock."""

    now, run_id = datetime.now(UTC), run_id or uuid.uuid4().hex
    name = f"{now.strftime('%Y%m%dT%H%M%S%fZ')}-{run_id}-{kind}-{uuid.uuid4().hex[:8]}"
    origin = {"command": command, "verification": KINDS[kind], **({"file": file} if file else {})}
    record = {
        "protocol": PROTOCOL,
        "run_id": run_id,
        "kind": kind,
        "observed_at": now.isoformat().replace("+00:00", "Z"),
        "checkpoint": asdict(checkpoint),
        "chain_hashes": None if chain is None else list(chain),
        "origin": origin,
    }
    _make_directory(state_dir / OBSERVATIONS)
    _create_json(state_dir / OBSERVATIONS / f"{name}.json", record)
    return name


def _observe(
    state_dir: Path, kind: str, chain: Sequence[str], *, command: str, run_id: str | None = None
) -> None:
    """Put the whole chain on record before anything depends on it. The same chain once."""

    if any(record.chain == tuple(chain) for record in _binding(state_dir)):
        _sync_directory(state_dir / OBSERVATIONS)  # its writer may have been killed before this
        return
    try:
        _append(state_dir, kind, Checkpoint.of(chain), chain, command=command, run_id=run_id)
    except OSError as exc:
        known = max((r.checkpoint.event_count for r in _binding(state_dir)), default=0)
        _report_unsaved(Checkpoint.of(chain), exc, chain[known:])
        raise


def _report_unsaved(checkpoint: Checkpoint, exc: Exception, tail: Sequence[str] = ()) -> None:
    print(
        f"UNSAVED EVIDENCE: {checkpoint} is not on record: {exc}. Stop the sync and make a copy "
        "of the vault and of the state directory now: if the chain falls back behind these "
        "events, nothing in the state directory will show it."
        + "".join(f"\n  unrecorded event hash {event_hash}" for event_hash in tail),
        file=sys.stderr,
    )


def _refuse(state_dir: Path, chain: Sequence[str], command: str) -> str:
    """Record a chain that contradicts the observations, for the person who decides.

    It binds nobody: the chain that was lost is accepted as soon as it is back. A
    fork that goes on is one fork, unless its record could be any chain's beginning.
    """

    records = _observations(state_dir)
    binding = [record for record in records if record.kind != REFUSED]
    for record in records:
        if record.chain is None:
            continue
        same_fork = (
            record.kind == REFUSED
            and _leads(record.checkpoint, chain)
            and not any(_leads(record.checkpoint, other.chain) for other in binding)
        )
        if record.chain == tuple(chain) or same_fork:
            return record.id
    return _append(state_dir, REFUSED, Checkpoint.of(chain), chain, command=command)


def _prove(
    state_dir: Path, chain: Sequence[str], claims: Iterable[Checkpoint] = (), *, command: str
) -> list[Observation]:
    """Hold every observation and ``claims`` against ``chain``; return what was checked.

    One that is not a prefix stops the sync, now and in every later run. Nothing is
    chosen, changed or removed.
    """

    records = _binding(state_dir)
    try:
        for claim in claims:
            claim.require_prefix_of(chain)
        for record in records:
            verify_prefix(record, chain)
    except ContinuityError as exc:
        try:
            kept = _refuse(state_dir, chain, command)
        except OSError as error:
            raise ContinuityError(
                f"{exc}; the chain in the vault is not on record: {error}"
            ) from exc
        raise ContinuityError(f"{exc}; the chain in the vault is on record as {kept}") from exc
    return records


def _longest(records: Iterable[Observation]) -> Observation | None:
    """Of records that all lead one chain. For any others this says nothing."""

    whole = (record for record in records if record.chain is not None)
    return max(whole, key=lambda record: record.checkpoint.event_count, default=None)


def _retire(
    state_dir: Path, chain: Sequence[str], checked: Sequence[Observation], *, run_id: str = ""
) -> None:
    """Move exactly those of ``checked`` that a longer record and checkpoint.json cover.

    ``checked`` was read before checkpoint.json was written. A file that has come since
    is not in it and stays. Nothing is deleted: the name in ``archive`` is synced first.
    ``run_id`` is a sync that still needs its records.
    """

    cover = _longest(record for record in _binding(state_dir) if _leads(record.checkpoint, chain))
    shown = _known(state_dir / CHECKPOINT)
    if cover is None or shown is None or not _leads(shown, chain):
        return
    limit = min(cover.checkpoint.event_count, shown.event_count)
    old = [
        record
        for record in checked
        if record.id != cover.id
        and record.run_id != run_id
        and record.checkpoint.event_count <= limit
        and _leads(record.checkpoint, cover.chain)
    ]
    if not old:
        return
    archive = state_dir / ARCHIVE
    _make_directory(archive)
    for record in old:
        target = archive / record.path.name
        if not _present(target):  # else a move that was killed half-way
            os.link(record.path, target)
        elif target.read_bytes() != record.path.read_bytes():
            raise ContinuityError(f"{target} is not the observation of that name")
    _sync_directory(archive)
    for record in old:
        os.unlink(record.path)
    _sync_directory(state_dir / OBSERVATIONS)


def _run_of(state_dir: Path, started: Checkpoint | None) -> str:
    """The sync that ``started`` belongs to. It only labels the records."""

    if started is not None:
        for record in reversed(_binding(state_dir)):
            if record.checkpoint == started:
                return record.run_id
    return uuid.uuid4().hex


# -- the views -----------------------------------------------------------------


def _known(path: Path) -> Checkpoint | None:
    return Checkpoint.load(path) if _recorded(path) else None


def _evidence(state_dir: Path) -> list[Checkpoint]:
    """What the three views say. It is checked too: an older version kept its evidence there."""

    known = (_known(state_dir / name) for name in VIEWS)
    return [checkpoint for checkpoint in known if checkpoint is not None]


def _record_checkpoint(state_dir: Path, kept: Checkpoint, chain: Sequence[str]) -> None:
    """Show ``kept`` unless a checkpoint of more events of ``chain`` is there."""

    path = state_dir / CHECKPOINT
    if _recorded(path):
        known = Checkpoint.load(path)
        known.require_prefix_of(chain)
        if known.event_count >= kept.event_count:
            return
    _write_json(path, asdict(kept))


def _hand_on(path: Path, record: Checkpoint, *, refused: bool = False) -> None:
    """Show ``record`` in ``path``, unless that has more events. Only a view: see ``_claim``.

    ``refused``: what is in ``path`` belongs to a chain that contradicts the evidence, so
    its count does not matter. The one that is not shown is printed.
    """

    dropped: Checkpoint | None = record
    try:
        known = _known(path)
        if known == record:
            return
        if known is None or refused or known.event_count < record.event_count:
            _write_json(path, asdict(record))
            dropped = known
    except (OSError, ContinuityError) as exc:
        print(f"{path.name} was not updated: {exc}", file=sys.stderr)
    if dropped is not None:
        print(f"{path.name} does not hold this record, keep it: {dropped}", file=sys.stderr)


def _claim(state_dir: Path, name: str, record: Checkpoint) -> None:
    """The caller's ``record``, or what a view said, becomes an observation of its own."""

    if not any(
        record == known.checkpoint or _leads(record, known.chain) for known in _binding(state_dir)
    ):
        _append(state_dir, HANDOFF, record, None, command="handoff", file=name)


def _save_claims(state_dir: Path, claims: Mapping[str, Checkpoint | None]) -> None:
    """After a failure, under the state lock: what only the caller has in memory."""

    for name, record in claims.items():
        if record is None:
            continue
        try:
            _claim(state_dir, name, record)
            shown, refused = None, False
            with contextlib.suppress(ContinuityError):  # unreadable: it stays, and stops the next
                shown = _known(state_dir / name)
            if shown is not None and shown != record:
                refused = any(
                    known.kind == REFUSED and _leads(shown, known.chain)
                    for known in _observations(state_dir)
                )
                if not refused:
                    _claim(state_dir, name, shown)  # it may be replaced now
        except ContinuityError:
            # The other records cannot be read. That stops the next sync, and this one is added.
            refused = False
            _append_or_report(state_dir, name, record)
        except OSError as exc:
            refused = False
            _report_unsaved(record, exc)
        _hand_on(state_dir / name, record, refused=refused)


def _append_or_report(state_dir: Path, name: str, record: Checkpoint) -> None:
    try:
        _append(state_dir, HANDOFF, record, None, command="handoff", file=name)
    except OSError as exc:
        _report_unsaved(record, exc)


@contextlib.contextmanager
def _holding(
    state_dir: Path, timeout: float, claims: Mapping[str, Checkpoint | None] | None = None
) -> Iterator[None]:
    """The state lock, for one whole command. ``claims`` are saved if the command fails.

    If another command keeps the lock, this one waits for it once more to save its
    claims. After that, or if the lock cannot be opened, it adds them without the lock,
    as new files with names of their own: they are in the memory of this process only,
    and its caller is about to end. No view is touched then. The holder cannot remove
    such a file, because ``_retire`` moves only what the holder itself has checked.
    """

    claims = claims or {}
    path = state_dir / LOCK
    lock = FileLock(str(path), timeout=timeout)
    try:
        _make_directory(state_dir, parents=True)
        lock.acquire()
    except OSError:  # a ``TimeoutError`` is one, too
        if any(record is not None for record in claims.values()):
            try:
                with _lock(path, timeout):
                    _save_claims(state_dir, claims)
            except OSError:
                records = {record: name for name, record in claims.items() if record is not None}
                for record, name in records.items():
                    _append_or_report(state_dir, name, record)
        raise
    try:
        try:
            yield
        except Exception:
            _save_claims(state_dir, claims)
            raise
    finally:
        lock.release()


def _state_of(path: Path) -> Path | None:
    """The state directory that ``path`` is in, if it is in one."""

    parent = path.parent.resolve()
    for directory in (parent, *parent.parents):
        if _present(directory / MARKER) and _present(directory / OBSERVATIONS):
            return directory
    return None


# -- the state directory of the version before ---------------------------------


def _prepare(
    state_dir: Path, chain: Sequence[str], claims: Iterable[Checkpoint] = (), *, command: str
) -> None:
    """Bring ``state_dir`` to this protocol. The marker is last, so a kill repeats it.

    The version before had its evidence in the views. Each becomes an observation; the
    files go to ``legacy`` once the chain is proven to contain all of them, and is on
    record itself. One that cannot be read stops this, after the others are on record.
    ``claims`` are the caller's receipts. The chain binds every later run once it is on
    record, so it must have passed them before that, too.
    """

    if _has_marker(state_dir):
        return
    if unreadable := _import_views(state_dir, chain):
        kept = _refuse(state_dir, chain, command)
        raise ContinuityError(f"{unreadable[0]}; the chain in the vault is on record as {kept}")
    _prove(state_dir, chain, claims, command=command)
    # The files may refuse to move for days. What each run reads must not wait for that.
    _observe(state_dir, "publish-observed", chain, command=command)
    _finish_import(state_dir)


def _has_marker(state_dir: Path) -> bool:
    marker = state_dir / MARKER
    if not _recorded(marker):
        return False
    try:
        version = json.loads(marker.read_text(encoding="utf-8"))["protocol"]
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise ContinuityError(f"unreadable {marker}: {exc!r}") from exc
    if version != PROTOCOL:
        raise ContinuityError(f"{marker} says protocol {version!r}, this is {PROTOCOL}")
    if not _recorded(state_dir / OBSERVATIONS):
        raise ContinuityError(f"{state_dir / OBSERVATIONS} is gone")
    return True


def _import_views(state_dir: Path, chain: Sequence[str]) -> list[ContinuityError]:
    """Put what the old files say on record, once each. Returns what could not be read."""

    batch, errors = uuid.uuid4().hex, []
    known = {
        (
            json.loads(record.path.read_text(encoding="utf-8"))["origin"].get("file"),
            record.checkpoint,
        )
        for record in _observations(state_dir)
        if record.kind == IMPORT
    }
    for name in (*VIEWS, JOURNAL):
        path = state_dir / name
        try:
            if not _recorded(path):
                continue
            if name == JOURNAL:
                record = Checkpoint.parse(_load_journal(path)["kept"])
            else:
                record = Checkpoint.load(path)
        except ContinuityError as exc:
            errors.append(exc)
            continue
        if (name, record) not in known:
            events = chain[: record.event_count] if _leads(record, chain) else None
            _append(state_dir, IMPORT, record, events, command="migration", run_id=batch, file=name)
    return errors


def _set_aside(state_dir: Path, name: str) -> None:
    """Move a file to ``legacy``. An earlier one of that name stays."""

    target = state_dir / LEGACY / name
    if _present(target):
        target = target.with_name(f"{name}-{uuid.uuid4().hex}")
    os.rename(state_dir / name, target)
    _sync_directory(state_dir / LEGACY)
    _sync_directory(state_dir)


def _finish_import(state_dir: Path) -> None:
    for name in (OBSERVATIONS, ARCHIVE, RESOLUTIONS, LEGACY):
        _make_directory(state_dir / name)
    old = [name for name in VIEWS if _recorded(state_dir / name)]
    for name in old:
        _set_aside(state_dir, name)
    imported = [record.checkpoint for record in _binding(state_dir) if record.kind == IMPORT]
    if imported and not _recorded(state_dir / CHECKPOINT):
        longest = max(imported, key=lambda checkpoint: checkpoint.event_count)
        _write_json(state_dir / CHECKPOINT, asdict(longest))
    _create_json(state_dir / MARKER, {"protocol": PROTOCOL})


# -- a person decides ----------------------------------------------------------


def resolve(
    vault: Path, state_dir: Path, keep: str, reason_file: Path, *, timeout: float = 30.0
) -> tuple[Checkpoint, list[str]]:
    """Accept the chain in ``vault``, which must contain the observation ``keep``.

    The observations that contradict the chain are listed in a new file in
    ``resolutions`` and are void from then on. They stay where they are, and any that
    is not listed still stops the sync. Without a conflict nothing is written.
    """

    try:
        reason = reason_file.read_bytes()
    except OSError as exc:
        raise UsageError(f"cannot read the reason: {exc}") from exc
    if not reason.strip():
        raise UsageError(f"there is no reason in {reason_file}")
    if not vault.is_dir() or vault.is_symlink():
        raise ContinuityError(f"no usable vault at {vault}")
    if not state_dir.is_dir():
        raise UsageError(f"there is no state directory at {state_dir}")
    repository = Repository(vault)
    with (
        _lock(state_dir.parent / SYNC_LOCK, timeout),
        _holding(state_dir, timeout),
        _locked(repository, timeout),
    ):
        chain = _chain(repository)
        migrated = _has_marker(state_dir)
        if not migrated:
            _import_views(state_dir, chain)
        records = {record.id: record for record in _observations(state_dir)}
        if keep not in records:
            raise UsageError(f"there is no observation {keep!r} to keep")
        verify_prefix(records[keep], chain)
        if chain and not records[keep].checkpoint.event_count:
            raise ContinuityError("an observation without events does not confirm any chain")
        voided = [
            record.id
            for record in records.values()
            if record.kind != REFUSED and not _leads(record.checkpoint, chain)
        ]
        aside = [name for name in (*VIEWS, JOURNAL) if not _agrees(state_dir / name, chain)]
        now = Checkpoint.of(chain)
        if not voided and not aside:
            return now, []
        if JOURNAL in aside:
            # Only its history is void. The content must be whole before the journal goes.
            journal = _load_journal(state_dir / JOURNAL)
            if journal["phase"] == "publishing":
                _roll_back(vault, state_dir, journal)
            else:
                _require_published(vault, state_dir, journal)
        known = _voided(state_dir)
        for path in _json_files(state_dir / ARCHIVE):  # they bind nobody, but the list is whole
            if path.stem not in known and not _leads(Observation.load(path).checkpoint, chain):
                voided.append(path.stem)
        _observe(state_dir, "resolve-observed", chain, command="resolve")
        for name in (RESOLUTIONS, LEGACY):
            _make_directory(state_dir / name)
        resolution = uuid.uuid4().hex
        _create_json(
            state_dir / RESOLUTIONS / f"{resolution}.json",
            {
                "protocol": PROTOCOL,
                "resolution_id": resolution,
                "kept": keep,
                "accepted": asdict(now),
                "voided": sorted(voided),
                "set_aside": aside,
                "reason_sha256": hashlib.sha256(reason).hexdigest(),
                "resolved_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                "operator": getpass.getuser(),
            },
        )
        for name in aside:
            _set_aside(state_dir, name)
        if not migrated:
            _finish_import(state_dir)
        _write_json(state_dir / CHECKPOINT, asdict(now))
    return now, sorted(voided)


def _agrees(path: Path, chain: Sequence[str]) -> bool:
    """Whether a view or the journal is absent, or tells of events that ``chain`` has."""

    try:
        if not _recorded(path):
            return True
        if path.name == JOURNAL:
            return _leads(Checkpoint.parse(_load_journal(path)["kept"]), chain)
        return _leads(Checkpoint.load(path), chain)
    except ContinuityError:
        return False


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


def _settle(
    vault: Path, state_dir: Path, journal: dict[str, Any], claims: Iterable[Checkpoint] = ()
) -> None:
    """Drop the journal, once the chain and ``checkpoint.json`` both cover ``kept``.

    Any failure keeps the journal: it may be the only record of those events. ``claims``
    are the caller's receipts, which the chain must pass before it is on record.
    """

    kept, chain = Checkpoint.parse(journal["kept"]), _chain(Repository(vault))
    _prove(state_dir, chain, (kept, *_evidence(state_dir), *claims), command="recover")
    _observe(state_dir, "publish-observed", chain, command="recover")
    _record_checkpoint(state_dir, kept, chain)
    (state_dir / JOURNAL).unlink()


def _recover_locked(vault: Path, state_dir: Path, claims: Sequence[Checkpoint] = ()) -> str:
    path, journal = state_dir / JOURNAL, None
    if _recorded(path):
        journal = _load_journal(path)
        if journal["phase"] == "publishing":
            # The old content comes back even if the history check then fails.
            _roll_back(vault, state_dir, journal)
        else:
            _require_published(vault, state_dir, journal)
    chain = _chain(Repository(vault))
    _prepare(state_dir, chain, claims, command="recover")
    if journal is None:
        _prove(state_dir, chain, (*_evidence(state_dir), *claims), command="recover")
        return "nothing to recover"
    if journal["phase"] == "publishing":
        _settle(vault, state_dir, journal, claims)
        return "rolled back an interrupted publish"
    try:
        _settle(vault, state_dir, journal, claims)
    except OSError as exc:
        raise FollowUpError(f"an earlier publish is live, but not recorded: {exc}") from exc
    return "finished recording a committed publish"


def recover(vault: Path, state_dir: Path, *, timeout: float = 30.0) -> str:
    """Finish or undo what a killed publish left; refuse if known events are gone."""

    with _holding(state_dir, timeout):
        if not _recorded(vault):
            _require_never_published(vault, state_dir)
            return "nothing to recover"
        if not vault.is_dir():
            raise PublishError(f"no vault at {vault}")
        with _locked(Repository(vault), timeout):
            return _recover_locked(vault, state_dir)


def _require_never_published(vault: Path, state_dir: Path) -> None:
    """A vault that is not there is a first install only if nothing says otherwise."""

    journal = state_dir / JOURNAL
    if _recorded(journal):
        raise ContinuityError(f"the vault is gone, but {journal} is still open")
    if not _has_marker(state_dir):
        if unreadable := _import_views(state_dir, []):
            raise unreadable[0]
    for checkpoint in _evidence(state_dir):
        checkpoint.require_prefix_of([])
    for record in _binding(state_dir):
        verify_prefix(record, [])
    if not _has_marker(state_dir):
        _finish_import(state_dir)


def start(
    vault: Path, state_dir: Path, *, require_nonzero: bool = False, timeout: float = 30.0
) -> Checkpoint | None:
    """Before a sync pulls or sends anything: recover, check, record the chain.

    One lock covers all three, and the chain becomes an observation only after it has
    passed every older one, so a forked chain never becomes the baseline. Without a
    vault there is nothing to record and the result is None.
    """

    with _holding(state_dir, timeout):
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
            migrated = _recorded(state_dir / MARKER)  # else ``_prepare`` makes checkpoint.json
            _recover_locked(vault, state_dir)
            chain = _chain(Repository(vault))
            checked = _prove(state_dir, chain, command="start")
            now = Checkpoint.of(chain)
            if require_nonzero and not now.event_count:
                raise ContinuityError("the vault holds no events, so the sync would prove nothing")
            _observe(state_dir, "start", chain, command="start")
            earlier = _longest(checked) if migrated else None
            if earlier is not None:  # a run that failed did not get to it
                covered = [record for record in checked if record is not earlier]
                try:
                    _record_checkpoint(state_dir, earlier.checkpoint, chain)
                    _retire(state_dir, chain, covered)
                except OSError as exc:
                    raise FollowUpError(f"an earlier sync is not recorded: {exc}") from exc
            _write_json(state_dir / START, asdict(now))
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

    The chain may have grown since the publish. All of it has been read here, so all
    of it goes on record first; checkpoint.json, which may fail, only shows it. Then
    the observations are read again for one that has come in between, and only those
    that were checked are retired. Each view is read once: what was checked counts.
    """

    checkpoint_path, start_path, published_path = (
        state_dir / name for name in (CHECKPOINT, START, PUBLISHED)
    )
    with _holding(state_dir, timeout, {PUBLISHED: published, START: started}):
        if not vault.is_dir() or vault.is_symlink():
            raise ContinuityError(f"no usable vault at {vault}")
        repository = Repository(vault)
        with _locked(repository, timeout):
            latest = _known(checkpoint_path)
            seen = [published, *(x for x in (started, _known(start_path)) if x is not None)]
            nonzero = all(checkpoint.event_count for checkpoint in seen)
            earlier = _known(published_path)  # of a sync that failed; it may well hold no events
            if earlier is not None:
                seen.append(earlier)
            chain = _chain(repository)
            claims = seen if latest is None else [latest, *seen]
            _prepare(state_dir, chain, claims, command="finish")
            checked = _prove(state_dir, chain, claims, command="finish")
            try:
                run_id = _run_of(state_dir, started)
                _observe(state_dir, "finish-observed", chain, command="finish", run_id=run_id)
            except OSError as exc:
                raise FollowUpError(f"published, but the last check is not saved: {exc}") from exc
            if latest is None:
                raise ContinuityError("there is no checkpoint.json, so nothing shows what was kept")
            if require_nonzero and not (nonzero and latest.event_count):
                raise ContinuityError("a record of this sync holds no events, so it proves nothing")
            # All are prefixes of one chain, so the one with the most events covers the others.
            needed = max(checkpoint.event_count for checkpoint in seen)
            if latest.event_count < needed:
                raise ContinuityError(
                    f"checkpoint.json fell back: {needed} events -> {latest.event_count}"
                )
            now = Checkpoint.of(chain)
            try:
                _write_json(checkpoint_path, asdict(now))
                _prove(state_dir, chain, command="finish")
                _retire(state_dir, chain, checked)
                start_path.unlink(missing_ok=True)
                published_path.unlink(missing_ok=True)
            except OSError as exc:
                raise FollowUpError(
                    f"published, but the last check is not recorded: {exc}"
                ) from exc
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

    with _holding(state_dir, timeout, {START: since}):
        return _publish(vault, staged, state_dir, since, forwarded, timeout, on_step)


def _publish(
    vault: Path,
    staged: Path,
    state_dir: Path,
    since: Checkpoint | None,
    forwarded: Path | None,
    timeout: float,
    on_step: Callable[[str], None],
) -> Checkpoint:
    _check_staged(vault, staged, state_dir)
    journal_path = state_dir / JOURNAL
    if vault.is_symlink():
        raise PublishError("the vault root must not be a symlink")
    if not _recorded(vault):
        _require_never_published(vault, state_dir)
        if since is not None:
            since.require_prefix_of([])
        _create(vault, state_dir)

    repository = Repository(vault)
    claims = () if since is None else (since,)
    with _locked(repository, timeout):
        try:
            _recover_locked(vault, state_dir, claims)  # checks every record in state_dir, too
        except FollowUpError as exc:  # the earlier content is live, ``staged`` is not
            raise PublishError(f"not published: {exc}") from exc
        chain = _chain(repository)
        checked = _prove(state_dir, chain, claims, command="publish")
        kept, run_id = Checkpoint.of(chain), _run_of(state_dir, since)
        _observe(state_dir, "publish-observed", chain, command="publish", run_id=run_id)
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
            _retire(state_dir, chain, checked, run_id=run_id)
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
        # One script writes this at a time, so the temporary name can be a fixed one.
        temporary = path.with_name(f"{path.name}.tmp")
        temporary.unlink(missing_ok=True)
        _place(path, text.encode("utf-8", "surrogateescape"), os.replace, temporary)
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


# -- a checkpoint outside of the sync -------------------------------------------


def save_checkpoint(vault: Path, out: Path, *, timeout: float = 30.0) -> Checkpoint:
    """An anchor of one's own, only ever replaced by a longer one of the same chain."""

    if (state_dir := _state_of(out)) is not None:
        raise PublishError(f"{state_dir} belongs to the sync; keep {out.name} somewhere else")
    chain = read_chain(vault, timeout=timeout)
    if _recorded(out):
        Checkpoint.load(out).require_prefix_of(chain)
    kept = Checkpoint.of(chain)
    out.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    _write_json(out, asdict(kept))
    return kept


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


def _receipts(args: argparse.Namespace) -> tuple[Checkpoint | None, Checkpoint | None]:
    """``--started`` and ``--published``. One that is unusable must not cost the other one."""

    claims: dict[str, Checkpoint | None] = {}
    problem: ContinuityError | None = None
    for name, option in ((START, "started"), (PUBLISHED, "published")):
        if not hasattr(args, option):
            continue
        try:
            claims[name] = _argument(f"--{option}", getattr(args, option))
            if name == PUBLISHED and claims[name] is None:
                raise ContinuityError("unusable --published: a publish always keeps a chain")
        except ContinuityError as exc:
            problem = problem or exc
    if problem is not None:
        with _holding(args.state_dir, args.timeout, claims):
            raise problem
    return claims[START], claims.get(PUBLISHED)


def _require_protocol(args: argparse.Namespace) -> None:
    """Refuse a script of another version at its first command, before it sends anything."""

    if args.command == "protocol":
        if args.expected != PROTOCOL:
            raise UsageError(f"this is protocol {PROTOCOL}, not {args.expected}")
    elif args.command in ("start", "recover", "publish", "finish"):
        # The script has its settings in the environment; since protocol 2 this is one more.
        said = os.environ.get("FLEET_SYNC_PROTOCOL")
        if said != str(PROTOCOL) and (said or os.environ.get("FLEET_SYNC_VIEW_SRC")):
            raise UsageError(
                f"the sync script does not use protocol {PROTOCOL}; install both files"
            )


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("protocol").add_argument("expected", type=int)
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
    resolve_parser = commands.add_parser("resolve")
    resolve_parser.add_argument("vault", type=Path)
    resolve_parser.add_argument("state_dir", type=Path)
    resolve_parser.add_argument("--keep-observation", required=True)
    resolve_parser.add_argument("--reason-file", type=Path, required=True)
    resolve_parser.add_argument("--timeout", type=float, default=30.0)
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
        _require_protocol(args)
        if args.command == "protocol":
            print(PROTOCOL)
        elif args.command == "resolve":
            kept, voided = resolve(
                args.vault,
                args.state_dir,
                args.keep_observation,
                args.reason_file,
                timeout=args.timeout,
            )
            print(f"accepted {kept.event_count} events, void: {', '.join(voided) or 'nothing'}")
        elif args.command == "recover":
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
            started, published = _receipts(args)
            assert published is not None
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
            started, _ = _receipts(args)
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
            kept = save_checkpoint(args.vault, args.out, timeout=args.timeout)
            print(f"{kept.event_count} events, head {kept.last_hash}")
        else:
            state_dir = _state_of(args.against)
            with _holding(state_dir, args.timeout) if state_dir else contextlib.nullcontext():
                before = Checkpoint.load(args.against)
            if args.require_nonzero and not before.event_count:
                raise ContinuityError("the checkpoint holds no events, so it proves nothing")
            chain = read_chain(args.vault, timeout=args.timeout)
            before.require_prefix_of(chain)
            print(f"kept {before.event_count} events, {len(chain) - before.event_count} new")
    except UsageError as exc:
        print(f"USAGE: {exc}", file=sys.stderr)
        return 2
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
        if args.command == "finish":  # the new content is live
            print(f"FOLLOW-UP: published, but the last check was not made: {exc}", file=sys.stderr)
            return 13
        print(f"PUBLISH: {exc}", file=sys.stderr)
        return 11
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

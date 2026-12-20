"""Cross-process locking and recoverable write transactions."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import shutil
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from functools import wraps
from pathlib import Path
from typing import Any, Concatenate, ParamSpec, TypeVar, cast

from ..core.context import RepositoryHost
from ..core.errors import IntegrityError
from ..core.models import MEMORY_EVENT_KINDS, EventKind, Tier
from ..core.ops_config import attachment_projection_cache_root
from ..core.vault_yaml import MAX_VAULT_YAML_BYTES, VaultYamlReadError, read_vault_yaml_bytes

_LOG = logging.getLogger(__name__)

#: Absolute ``time.monotonic()`` instant after which acquiring the vault lock
#: gives up with ``TimeoutError``. ``None`` (the default) keeps the historic
#: unbounded wait that writers rely on. Recall sets it around its index
#: preparation so a worker stuck behind an externally held ``.memfw.lock``
#: ends at the caller's deadline and frees its ``max_inflight`` slot.
_LOCK_DEADLINE: ContextVar[float | None] = ContextVar("memfw_vault_lock_deadline", default=None)


@contextmanager
def bounded_lock_wait(deadline: float | None) -> Iterator[None]:
    """Bound every vault-lock acquisition in this context by ``deadline``.

    ``deadline`` is an absolute ``time.monotonic()`` value; ``None`` or an
    infinite value leaves the wait unbounded. A lock already held by this
    thread is re-entered at once, so only a real wait can time out. The wait
    raises ``TimeoutError`` and never reports success without the lock.
    """

    if deadline is None or deadline == float("inf"):
        yield
        return
    token = _LOCK_DEADLINE.set(deadline)
    try:
        yield
    finally:
        _LOCK_DEADLINE.reset(token)


class VaultUnreadableError(OSError):
    """Raised when a vault file outside ``concepts/`` cannot be read.

    ``message`` exists so pickle and copy (``type(e)(*e.args)``) can rebuild it;
    callers raise it without arguments.
    """

    def __init__(self, message: str = "vault_unreadable") -> None:
        super().__init__(message)


_KNOWLEDGE_CARD_OPERATIONS = frozenset(
    {"create_knowledge_card", "validate_knowledge_cards", "repoint_knowledge_sources"}
)


def _claim_creation(host: RepositoryHost, identifier: str, digest: str) -> None:
    """Bind a checked-absent path to its intended bytes before the first write."""
    manifest = getattr(host._mutation_local, "manifest", None)
    if manifest is None:
        return
    manifest["claims"].append(identifier)
    manifest["claim_hashes"][identifier] = digest
    host._atomic_write(host.pending_path, json.dumps(manifest, sort_keys=True).encode("utf-8"))


def _matches_version(path: Path, hashes: set[str]) -> bool:
    """A target or an id alone never proves ownership of the current bytes."""
    if path.is_symlink() or not path.is_file():
        return False
    try:
        if hashes and hashlib.sha256(path.read_bytes()).hexdigest() in hashes:
            return True
    except FileNotFoundError:
        return False
    _LOG.warning("recovery kept %s: no matching transaction or deleted version", path.name)
    return False


P = ParamSpec("P")
R = TypeVar("R")
S = TypeVar("S", bound=RepositoryHost)


def _serialized(
    method: Callable[Concatenate[S, P], R],
) -> Callable[Concatenate[S, P], R]:
    @wraps(method)
    def wrapper(self: S, /, *args: P.args, **kwargs: P.kwargs) -> R:
        operation = getattr(method, "__name__", "")
        with self._locked():
            depth = getattr(self._mutation_local, "depth", 0)
            if depth:
                return method(self, *args, **kwargs)
            if operation == "recover_pending":
                return method(self, *args, **kwargs)
            if self.pending_path.exists() and not self._recovering:
                raise IntegrityError("A pending transaction needs explicit `memfw recover`")
            if (
                (self.root / ".event-append.pending.json").exists()
                and operation not in {"recover_pending", "fsck"}
                and not self._recovering
            ):
                raise IntegrityError("A pending event append needs explicit `memfw recover`")
            if operation == "capture_event":
                # Metadata-only event appends have their own append-intent WAL.
                # Keep Markdown mutations on the full transaction/fingerprint path.
                self._mutation_local.depth = 1
                self._mutation_local.fast_event_append = True
                try:
                    return method(self, *args, **kwargs)
                finally:
                    self._mutation_local.depth = 0
                    if hasattr(self._mutation_local, "fast_event_append"):
                        del self._mutation_local.fast_event_append
            baseline = self._tree_fingerprint()
            before_events = self.events_path.read_bytes() if self.events_path.exists() else b""
            targets = self._transaction_targets(operation, args, kwargs)
            before_ids = (
                sorted(p.stem for p in self.memories_dir.glob("*.md"))
                if self.memories_dir.exists()
                else []
            )
            manifest: dict[str, Any] = {
                "operation": operation,
                "targets": targets,
                "before_ids": before_ids,
                "before_log_hash": hashlib.sha256(before_events).hexdigest(),
                "archive_id": str(args[0]) if operation == "cold_archive" and args else None,
                "claims": [],
                "claim_hashes": {},
            }
            if operation == "configure":
                before_config = read_vault_yaml_bytes(self.root) or b""
                manifest["before_config_b64"] = base64.b64encode(before_config).decode("ascii")
                manifest["before_config_hash"] = hashlib.sha256(before_config).hexdigest()
            self._atomic_write(
                self.pending_path,
                json.dumps(manifest, sort_keys=True).encode("utf-8"),
            )
            self._mutation_local.depth = 1
            self._mutation_local.manifest = manifest
            try:
                self._mutation_local.event_cache = self.events()
                event_cache_start = len(self._mutation_local.event_cache)
                self._mutation_local.event_memory_ids = {
                    event.memory_id for event in self._mutation_local.event_cache
                }
                self._mutation_local.defer_events = operation == "add_many"
                result = method(self, *args, **kwargs)
                if self._mutation_local.defer_events:
                    appended = self._mutation_local.event_cache[event_cache_start:]
                    if appended:
                        existing = (
                            self.events_path.read_bytes() if self.events_path.exists() else b""
                        )
                        lines = b"".join(
                            (event.model_dump_json() + "\n").encode() for event in appended
                        )
                        self._atomic_write(self.events_path, existing + lines)
                        self._seed_event_cursor(
                            len(getattr(self._mutation_local, "event_cache", [])),
                            appended[-1].event_hash,
                        )
            except BaseException:
                if self._tree_fingerprint() == baseline:
                    self.pending_path.unlink(missing_ok=True)
                raise
            else:
                self.pending_path.unlink(missing_ok=True)
                return result
            finally:
                self._mutation_local.depth = 0
                if hasattr(self._mutation_local, "manifest"):
                    del self._mutation_local.manifest
                if hasattr(self._mutation_local, "event_cache"):
                    del self._mutation_local.event_cache
                if hasattr(self._mutation_local, "event_memory_ids"):
                    del self._mutation_local.event_memory_ids
                if hasattr(self._mutation_local, "defer_events"):
                    del self._mutation_local.defer_events

    return cast(Callable[Concatenate[S, P], R], wrapper)


class TransactionMixin:
    @contextmanager
    def _locked(self: RepositoryHost) -> Iterator[None]:
        self.root.mkdir(parents=True, exist_ok=True)
        deadline = _LOCK_DEADLINE.get()
        if deadline is None:
            with self._thread_lock, self._file_lock:
                yield
            return
        with ExitStack() as stack:
            if not self._thread_lock.acquire(timeout=max(0.0, deadline - time.monotonic())):
                raise TimeoutError("vault lock wait exceeded its deadline")
            stack.callback(self._thread_lock.release)
            try:
                # filelock.Timeout subclasses TimeoutError; timeout=0 tries once.
                self._file_lock.acquire(timeout=max(0.0, deadline - time.monotonic()))
            except TimeoutError:
                raise TimeoutError("vault lock wait exceeded its deadline") from None
            stack.callback(self._file_lock.release)
            yield

    @staticmethod
    def _atomic_write(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary = path.with_name(path.name + ".tmp")
        with temporary.open("wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)

    def _tree_fingerprint(self: RepositoryHost) -> str:
        digest = hashlib.sha256()
        if not self.root.exists():
            return digest.hexdigest()
        for path in sorted(self.root.rglob("*")):
            try:
                regular = path.is_file()
            except OSError:
                # Metadata unreadable (e.g. symlink into 0000 dir or entry in r-- dir):
                # treat as non-file consistently across Python 3.11 and 3.14.
                regular = False
            if not regular or path.name in {".memfw.lock", ".pending.json"}:
                continue
            relative = path.relative_to(self.root)
            unreadable = False
            try:
                body: bytes | None = (
                    read_vault_yaml_bytes(self.root)
                    if path == self.config_path
                    else path.read_bytes()
                )
            except OSError as exc:
                # An atomic-write temporary (``*.tmp``) renamed or removed by a
                # concurrent writer after the walk listed it was never part of
                # the vault's content. Any other vanished file still counts.
                if isinstance(exc, FileNotFoundError) and path.name.endswith(".tmp"):
                    continue
                # A concept anchor that cannot be read must not take the vault
                # down. Alias expansion reports that failure and keeps FTS.
                if not relative.parts or relative.parts[0] != "concepts":
                    unreadable = True
                body = None
            if unreadable:
                raise VaultUnreadableError() from None
            digest.update(relative.as_posix().encode())
            digest.update(b"\0")
            if body is None:
                digest.update(b"unreadable")
                continue
            digest.update(hashlib.sha256(body).digest())
        return digest.hexdigest()

    def _transaction_targets(
        self: RepositoryHost, operation: str, args: tuple[Any, ...], kwargs: dict[str, Any]
    ) -> list[str]:
        memory_id = kwargs.get("memory_id")
        if (
            memory_id is None
            and args
            and operation in {"update", "delete", "restore_cold", "autowarm"}
        ):
            memory_id = args[0]
        if operation == "rollback" and args:
            target_event = next((e for e in self.events() if e.event_id == args[0]), None)
            memory_id = target_event.memory_id if target_event else None
        if operation in {"create_knowledge_card", "repoint_knowledge_sources"} and args:
            memory_id = str(args[0])
        if operation in {"decide_proposal", "apply_proposal"} and kwargs.get("payload"):
            # An approved proposal may carry a DELETE (or an update). Without the
            # target here an interrupted run leaves recovery nothing to reconcile
            # or to replay the derived-store cascade for.
            memory_id = kwargs["payload"].get("memory_id")
        if operation == "create_knowledge_card":
            memory_ids = [str(args[0])] if args else []
        elif operation == "validate_knowledge_cards":
            cards_dir = self.root / "knowledge" / "cards"
            memory_ids = (
                sorted(path.stem for path in cards_dir.glob("*.md")) if cards_dir.exists() else []
            )
        elif operation == "repoint_knowledge_sources":
            old_source_id = str(args[0]) if args else ""
            cards_dir = self.root / "knowledge" / "cards"
            memory_ids = []
            if cards_dir.exists():
                for path in cards_dir.glob("*.md"):
                    if old_source_id in path.read_text(encoding="utf-8"):
                        memory_ids.append(path.stem)
        elif operation == "add_many":
            documents = args[0] if args else []
            memory_ids = [
                str(document["memory_id"]) for document in documents if document.get("memory_id")
            ]
        elif operation == "cold_archive":
            requested_ids = kwargs.get("memory_ids")
            memory_ids = [
                doc.id
                for doc in self.list()
                if doc.tier == Tier.COLD
                and not doc.is_stub
                and (requested_ids is None or doc.id in requested_ids)
            ]
        elif operation == "fsck":
            memory_ids = (
                sorted({p.stem for p in self.memories_dir.glob("*.md")})
                if self.memories_dir.exists()
                else []
            )
        else:
            memory_ids = [str(memory_id)] if memory_id else []
        return sorted(set(memory_ids))

    @_serialized
    def recover_pending(self: RepositoryHost) -> list[str]:
        """Explicitly reconcile current files to the last committed event projection."""
        cleaned: list[str] = []
        if self.recover_event_append():
            cleaned.append("events.jsonl")
        if not self.pending_path.exists():
            stage_path = self.root / ".staging" / "capture-candidates.jsonl"
            stage_intent = self.root / ".staging" / "capture-candidates.pending.json"
            if stage_intent.exists():
                from .capture_stage import recover_stage_intent

                if recover_stage_intent(self, stage_path):
                    cleaned.append(".staging/capture-candidates.jsonl")
            if self.recover_log_compaction():
                cleaned.append("events.jsonl")
            candidates = [
                self.root / ".pending.json.tmp",
                self.events_path.with_name("events.jsonl.tmp"),
                self.log_catalog_path.with_name("catalog.json.tmp"),
                self.root / "events.head.tmp",
            ]
            if self.memories_dir.exists():
                candidates.extend(self.memories_dir.glob("*.md.tmp"))
            if self.history_dir.exists():
                candidates.extend(self.history_dir.rglob("*.tmp"))
            if self.archives_dir.exists():
                candidates.extend(self.archives_dir.glob("*.tar.zst.tmp"))
            if self.log_segments_dir.exists():
                candidates.extend(self.log_segments_dir.glob("*.tar.zst.tmp"))
            if self.proposals_dir.exists():
                candidates.extend(self.proposals_dir.glob("*.md.tmp"))
            attachments_dir = self.root / "attachments"
            if attachments_dir.exists():
                candidates.extend(attachments_dir.glob("*.md.tmp"))
                candidates.extend((attachments_dir / "proxies").glob("*.md.tmp"))
            for candidate in candidates:
                if candidate.exists():
                    candidate.unlink()
                    cleaned.append(candidate.relative_to(self.root).as_posix())
            # Only remove orphaned files after the referenced archive chain and
            # active log both verify. The uncommitted files duplicate the still
            # authoritative active log because compaction commits its catalog
            # before truncating that log.
            self.events()
            _, records = self._log_segments()
            referenced = {str(record["name"]) for record in records}
            if self.log_segments_dir.exists():
                for pattern in (
                    "segment-*.tar.zst",
                    "summary-segment-*.tar.zst",
                    "summary-container-*.tar.zst",
                ):
                    for segment in self.log_segments_dir.glob(pattern):
                        if segment.name not in referenced:
                            segment.unlink()
                            cleaned.append(segment.relative_to(self.root).as_posix())
            self._reconcile_proposal_objects(self.events())
            # No import of attachments here: that edge cycles the two packages.
            # The attachment mixin supplies the retry; a host without it no-ops.
            # Finished private indexes only. A .live file and the shared index stay.
            # None means an attachment projection cannot legally exist, so there
            # is no cleanup target. An explicit cache inside the vault raises.
            retry_private = cast(
                Callable[[], None] | None,
                getattr(self, "_retry_finished_private_indexes", None),
            )
            if (
                retry_private is not None
                and attachment_projection_cache_root(self.root) is not None
            ):
                retry_private()
            return cleaned
        try:
            manifest = json.loads(self.pending_path.read_text(encoding="utf-8"))
            targets = []
            for item in manifest.get("targets", []):
                try:
                    targets.append(self._check_id(item))
                except IntegrityError:
                    # fsck inventories even invalid filenames for quarantine.
                    # They can never be valid recovery or history targets.
                    if manifest.get("operation") != "fsck":
                        raise
            # A file that merely appeared since ``before_ids`` is NOT evidence: an
            # external tool can drop one at any time. Only ids the transaction
            # claimed before writing are added as ownable targets.
            raw_claims = manifest.get("claims", [])
            if not isinstance(raw_claims, list) or not all(
                isinstance(item, str) for item in raw_claims
            ):
                raise ValueError("Invalid claims")
            claims = {self._check_id(item) for item in raw_claims}
            targets.extend(claims)
            targets = sorted(set(targets))
            hashes = manifest.get("claim_hashes", {})
            if not isinstance(hashes, dict):
                raise ValueError("Invalid claim hashes")
            claim_hashes = {key: hashes[key] for key in claims if isinstance(hashes.get(key), str)}
        except (OSError, ValueError, TypeError) as exc:
            raise IntegrityError("Pending transaction manifest is invalid") from exc
        self._recovering = True
        try:
            state = self.replay()
            event_list = self.events()
            self._reconcile_proposal_objects(event_list)
            if event_list:
                self._seed_event_cursor(len(event_list), event_list[-1].event_hash)
            changed: list[str] = []
            proposal_deleted: list[str] = []
            for memory_id in targets:
                if manifest.get("operation") in _KNOWLEDGE_CARD_OPERATIONS:
                    card_path = self.root / "knowledge" / "cards" / f"{memory_id}.md"
                    knowledge_events = [
                        event
                        for event in event_list
                        if event.memory_id == memory_id
                        and event.kind
                        in {
                            EventKind.KNOWLEDGE_CARD_CREATE,
                            EventKind.KNOWLEDGE_SOURCE_MISSING,
                            EventKind.KNOWLEDGE_SOURCE_REPOINT,
                        }
                    ]
                    if not knowledge_events:
                        if memory_id in claim_hashes and _matches_version(
                            card_path, {claim_hashes[memory_id]}
                        ):
                            card_path.unlink(missing_ok=True)
                            changed.append(memory_id)
                        continue
                    expected_card_hash = knowledge_events[-1].after_hash
                    if (
                        not card_path.exists()
                        or hashlib.sha256(card_path.read_bytes()).hexdigest() != expected_card_hash
                    ):
                        raise IntegrityError(
                            "Cannot recover knowledge card "
                            f"{memory_id}: committed card bytes are missing or differ"
                        )
                    continue
                path = self._current_path(memory_id)
                digest = state.get(memory_id)
                if digest is None:
                    # Only a hard DELETE authorizes erasure of logged versions.
                    # A missing key or an external deletion is not a hard DELETE.
                    deleted = any(
                        event.kind == EventKind.DELETE and event.memory_id == memory_id
                        for event in event_list
                    )
                    owned_hashes = {
                        digest
                        for event in event_list
                        if deleted
                        and event.memory_id == memory_id
                        and event.kind in MEMORY_EVENT_KINDS
                        for digest in (event.before_hash, event.after_hash)
                        if digest is not None
                    }
                    claimed = memory_id in claim_hashes and memory_id not in state
                    if claimed:
                        owned_hashes.add(claim_hashes[memory_id])
                    if _matches_version(path, owned_hashes):
                        if deleted:
                            self._preserve_shared_body_before_erasure(memory_id)
                        path.unlink(missing_ok=True)
                        changed.append(memory_id)
                    if claimed:
                        # Initial versions only create an empty history directory.
                        # Never recursively remove unrelated files it now contains.
                        history = self.history_dir / memory_id
                        if (
                            history.is_dir()
                            and not history.is_symlink()
                            and not any(history.iterdir())
                        ):
                            history.rmdir()
                    if deleted:
                        shutil.rmtree(self.history_dir / memory_id, ignore_errors=True)
                        for quarantined in self._quarantined_files(memory_id):
                            quarantined.unlink(missing_ok=True)
                        from ..storage import remove_memory_from_archives

                        remove_memory_from_archives(self, memory_id)
                        self.index_path.unlink(missing_ok=True)
                        Path(f"{self.index_path}-wal").unlink(missing_ok=True)
                        Path(f"{self.index_path}-shm").unlink(missing_ok=True)
                        # The DELETE is committed (directly, or inside an approved
                        # proposal or another operation) but the interrupted run
                        # may not have reached the derived-store cascade; replay
                        # it (idempotent; each step fails on its own, never here).
                        from .cascade import cascade_delete, note_failure

                        try:
                            cascade_delete(self.root, memory_id)
                        except Exception:
                            _LOG.debug("delete cascade replay for %s failed", memory_id)
                            note_failure("cascade")
                        if manifest.get("operation") == "apply_proposal":
                            # ``apply_proposal`` deletes as ``human`` and preserves no
                            # proposal, so erasing every proposal that targets the
                            # memory is exactly what the interrupted run would have
                            # done. Other operations choose what to preserve; those
                            # are not guessed at here. The remaining steps of a real
                            # delete (clearing ``superseded_by`` references, card
                            # validation) are replayed after the manifest is removed.
                            self._erase_target_proposals(memory_id, actor="human")
                            proposal_deleted.append(memory_id)
                    continue
                if self._has_version(memory_id, digest):
                    raw = self._read_version(memory_id, digest)
                elif path.exists() and hashlib.sha256(path.read_bytes()).hexdigest() == digest:
                    raw = path.read_bytes()
                else:
                    raise IntegrityError(
                        f"Cannot recover {memory_id}: committed Markdown is missing"
                    )
                if not path.exists() or path.read_bytes() != raw:
                    self._atomic_write(path, raw)
                    changed.append(memory_id)
            if manifest.get("operation") == "cold_archive":
                archive_id = manifest.get("archive_id")
                if archive_id and not any(doc.archive_ref == archive_id for doc in self.list()):
                    (self.archives_dir / f"{archive_id}.tar.zst").unlink(missing_ok=True)
            if manifest.get("operation") in {"restore_cold", "autowarm"}:
                for memory_id in targets:
                    terminal_hash = state.get(memory_id)
                    if terminal_hash is None:
                        continue
                    if not self._has_version(memory_id, terminal_hash):
                        continue
                    try:
                        terminal = self.parse(
                            self._read_version(memory_id, terminal_hash).decode("utf-8"),
                            expected_id=memory_id,
                        )
                    except (UnicodeDecodeError, ValueError, IntegrityError):
                        continue
                    if terminal.is_stub:
                        continue
                    memory_events = [event for event in event_list if event.memory_id == memory_id]
                    stub_positions = [
                        index
                        for index, event in enumerate(memory_events)
                        if event.kind == EventKind.UPDATE
                        and event.details.get("storage") == "cold_stub"
                    ]
                    last_stub_position = stub_positions[-1] if stub_positions else -1
                    restored_after_stub = any(
                        event.kind == EventKind.MEMORY_RESTORE
                        for event in memory_events[last_stub_position + 1 :]
                    )
                    if restored_after_stub:
                        from ..storage import remove_memory_from_archives

                        remove_memory_from_archives(self, memory_id)
            if manifest.get("operation") == "configure":
                config_hash = hashlib.sha256(read_vault_yaml_bytes(self.root) or b"").hexdigest()
                committed_hashes = {
                    event.details.get("after_config_hash")
                    for event in event_list
                    if event.kind == EventKind.CONFIG_CHANGE
                }
                if config_hash not in committed_hashes:
                    before_config = base64.b64decode(
                        manifest.get("before_config_b64", ""), validate=True
                    )
                    if len(before_config) > MAX_VAULT_YAML_BYTES:
                        raise VaultYamlReadError("config_too_large")
                    if before_config:
                        self._atomic_write(self.config_path, before_config)
                    else:
                        self.config_path.unlink(missing_ok=True)
            temporary_candidates = [
                self.pending_path.with_name(self.pending_path.name + ".tmp"),
                self.events_path.with_name("events.jsonl.tmp"),
                self.root / "events.head.tmp",
            ]
            if self.memories_dir.exists():
                temporary_candidates.extend(self.memories_dir.glob("*.md.tmp"))
            if self.history_dir.exists():
                temporary_candidates.extend(self.history_dir.rglob("*.md.tmp"))
            if self.archives_dir.exists():
                temporary_candidates.extend(self.archives_dir.glob("*.tar.zst.tmp"))
            for candidate in temporary_candidates:
                candidate.unlink(missing_ok=True)
            if self.recover_log_compaction():
                changed.append("events.jsonl")
            if manifest.get("operation") in {
                "add_attachment_record",
                "add_reference_record",
                "detach_attachment",
                "record_missing_attachments",
                "relink_attachment",
                "purge_attachment",
                "purge_orphan_blobs",
            }:
                changed.extend(cast(Any, self)._reconcile_attachment_records(event_list))
            if manifest.get("operation") == "add_proxy_record":
                changed.extend(cast(Any, self)._reconcile_proxy_records(event_list))
            if manifest.get("operation") in {"delete", "fsck"}:
                self.validate_knowledge_cards()
            # Keep the manifest until every reconcile above has returned.
            # Unlinking it first drops the attachment retry when a later step crashes.
            self.pending_path.unlink(missing_ok=True)
            self._recovering = False
            if proposal_deleted:
                # The last two steps of a real ``delete``: they write (an update
                # per dangling ``superseded_by``, card repairs), so they run as
                # ordinary transactions once the manifest is gone and normal
                # pending-manifest protection is back in force. If a cleanup
                # transaction fails mid-write and leaves ``.pending.json``, stop
                # immediately so subsequent work never overwrites recovery state.
                from .operations import _clear_superseded_by_refs

                for memory_id in proposal_deleted:
                    _clear_superseded_by_refs(self, memory_id, actor="human")
                    if self.pending_path.exists():
                        raise IntegrityError(
                            "Post-recovery cleanup left a pending transaction; run fsck"
                        )
                try:
                    self.validate_knowledge_cards()
                except Exception:
                    if self.pending_path.exists():
                        raise
                    _LOG.warning("card validation after recovery failed; run fsck", exc_info=True)
            return changed
        finally:
            self._recovering = False

    def _reconcile_proposal_objects(self: RepositoryHost, events: list[Any]) -> None:
        """Remove uncommitted/erased proposal objects after an interrupted write."""
        if not self.proposals_dir.exists():
            return
        committed: dict[str, str] = {}
        erased: set[str] = set()
        for event in events:
            proposal_id = event.details.get("proposal_id")
            if not isinstance(proposal_id, str):
                continue
            if event.kind == EventKind.AGENT_PROPOSAL:
                source_hash = event.details.get("source_hash")
                if isinstance(source_hash, str):
                    committed[proposal_id] = source_hash
            elif event.kind == EventKind.PROPOSAL_ERASE:
                erased.add(proposal_id)
        for path in sorted(self.proposals_dir.glob("*.md")):
            proposal_id = path.stem
            if proposal_id in erased:
                path.unlink(missing_ok=True)
                continue
            expected = committed.get(proposal_id)
            if expected is None or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
                path.unlink(missing_ok=True)

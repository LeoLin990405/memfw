"""The stage -> check -> approve state machine for wiki entries.

``stage`` writes candidates as ``staged``. ``check`` re-reads each source
memory and either moves the entry to ``checked`` or records why not.
``approve`` only takes ``checked`` entries and runs the same verification
again, so a source that changed between the two steps blocks approval.
Every failure code is fixed text; no entry or source text goes into it.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from memfw.core.catalog_admit import document_privacy_class
from memfw.core.models import MemoryDocument
from memfw.core.repository import Repository
from memfw.ports.privacy import admits, strictest

from .job_builder import DEFAULT_CLEARANCE, WikiCandidate, sections, source_hash
from .store import WikiEntry, WikiStore


class WikiError(ValueError):
    """A refused wiki operation; ``code`` is a fixed token."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def stage(root: Path | str, candidates: list[WikiCandidate]) -> dict[str, list[str]]:
    """Write candidates as ``staged``. An unchanged existing entry keeps its status."""

    store = WikiStore(root)
    result: dict[str, list[str]] = {"staged": [], "unchanged": []}
    for item in candidates:
        existing = store.get(item.id)
        if (
            existing is not None
            and existing.source_hash == item.source_hash
            and existing.text == item.text
            and existing.privacy == item.privacy
        ):
            result["unchanged"].append(item.id)
            continue
        store.put(
            WikiEntry(
                id=item.id,
                status="staged",
                title=item.title,
                text=item.text,
                privacy=item.privacy,
                source_id=item.source_id,
                source_hash=item.source_hash,
                tenant=item.tenant,
            )
        )
        result["staged"].append(item.id)
    return result


def _verify(
    repository: Repository,
    entry: WikiEntry,
    clearance: frozenset[str],
) -> list[str]:
    try:
        document: MemoryDocument | None = repository.get(entry.source_id)
    except Exception:  # noqa: BLE001 - a bad source reads as missing, no detail leaks
        document = None
    if document is None:
        return ["source_missing"]
    failures: list[str] = []
    level = document_privacy_class(
        document,
        legacy=repository.legacy_privacy_default(),
        unified=repository.privacy_missing_unified(),
    )
    if not admits(clearance, level):
        failures.append("privacy_not_admitted")
    if strictest([entry.privacy, level]) != entry.privacy:
        failures.append("privacy_looser_than_source")
    if entry.privacy not in ("public", "shared"):
        failures.append("privacy_not_releasable")
    if document.tenant != entry.tenant:
        failures.append("tenant_mismatch")
    if source_hash(document) != entry.source_hash:
        failures.append("source_changed")
    if not any(entry.text in body for _, body in sections(document)):
        failures.append("text_not_in_source")
    return failures


def _select(store: WikiStore, ids: list[str] | None, status: str) -> list[WikiEntry]:
    if ids is None:
        return store.list(status)
    found: list[WikiEntry] = []
    for entry_id in ids:
        entry = store.get(entry_id)
        if entry is None:
            raise WikiError("unknown_entry")
        found.append(entry)
    return found


def check(
    root: Path | str,
    ids: list[str] | None = None,
    *,
    clearance: frozenset[str] = DEFAULT_CLEARANCE,
) -> dict[str, dict[str, list[str]]]:
    """Verify ``staged`` (or the named) entries; returns ``{id: failure codes}``."""

    store = WikiStore(root)
    repository = Repository(Path(root))
    report: dict[str, dict[str, list[str]]] = {"checked": {}, "failed": {}}
    for entry in _select(store, ids, "staged"):
        if entry.status == "approved":
            raise WikiError("already_approved")
        failures = _verify(repository, entry, clearance)
        if failures:
            store.put(replace(entry, status="staged", failures=tuple(failures)))
            report["failed"][entry.id] = failures
        else:
            store.put(replace(entry, status="checked", failures=()))
            report["checked"][entry.id] = []
    return report


def approve(
    root: Path | str,
    ids: list[str],
    *,
    clearance: frozenset[str] = DEFAULT_CLEARANCE,
) -> list[str]:
    """Approve ``checked`` entries; refuses (all-or-nothing) if any is not ready."""

    store = WikiStore(root)
    repository = Repository(Path(root))
    entries = _select(store, ids, "checked")
    for entry in entries:
        if entry.status != "checked":
            raise WikiError("not_checked")
        if _verify(repository, entry, clearance):
            raise WikiError("verification_failed")
    for entry in entries:
        store.put(replace(entry, status="approved", failures=()))
    store.rebuild_index()
    return [entry.id for entry in entries]

"""Reading the vault for ``sync``: which memories may go to Qdrant, and their text.

Memory files are read with the fail-closed reference reader
(``memfw.ports.reference``); a file it cannot parse is left out. A memory's
privacy level follows the L0 rules (``memfw.ports.privacy.effective_level``):
the strictest of the ``privacy`` field (missing: the vault's
``legacy_privacy_default``, ``local-private`` when unset), the ``privacy:`` and
``sensitivity:`` tags and a top-level ``sensitivity`` key. Only levels in the
clearance (``public``/``shared``, never ``local-private``) are sent.
"""

from __future__ import annotations

import hashlib
import os
import re
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from typing import Any

from ._ports import (
    REMOTE_CLEARANCE,
    AdapterVaultConfig,
    MemoryFile,
    admits,
    effective_level,
    is_change_event,
    iter_memories,
    legacy_default_from_config,
    read_adapter_vault_config,
)


def vault_key(root: Path | str) -> str:
    """The first 24 hex digits of sha256 of the vault's resolved path, as spelled.

    This is memfw's earlier usage key; memfw's own key now uses the stored
    letter case while the delete-cascade switch is on, so the two differ for
    a vault named in another case. The delete cascade does not use this key
    (``forget residue`` reads Qdrant through its manifest).
    """

    resolved = str(Path(root).expanduser().resolve())
    return hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:24]


def load_vault_config(vault: Path) -> AdapterVaultConfig:
    """Read one bounded config generation with memfw's privacy defaults."""

    import yaml

    return read_adapter_vault_config(vault, yaml, legacy_default_from_config)


_VAULT_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def check_vault_id(value: Any) -> str:
    """An operator-chosen vault id: 1-64 of lower-case letters, digits, ``.``, ``_``, ``-``."""

    if not isinstance(value, str) or not _VAULT_ID.fullmatch(value):
        raise ValueError("vault_id must be 1-64 lower-case letters, digits, '.', '_' or '-'")
    return value


def configured_vault_id(config: AdapterVaultConfig) -> str:
    """The accepted attachment vault UUID, or the local path-key sentinel."""

    value = config.vault_id
    if value is None:
        return ""
    try:
        return value if str(uuid.UUID(value)) == value else ""
    except ValueError:
        return ""


def points_key(vault: Path | str, vault_id: str = "") -> str:
    """The key every point of this vault carries (24 hex digits).

    With a ``vault_id`` (required for a remote collection, which several hosts
    may share) it is derived from that id, so the same vault path on two hosts
    never collides; otherwise from the vault's resolved path on this host.
    """

    if vault_id:
        return hashlib.sha256(f"vault_id:{vault_id}".encode()).hexdigest()[:24]
    return vault_key(vault)


def _legacy_legacy_privacy(vault: Path) -> str:
    """The legacy privacy default from the current bounded vault config."""

    return load_vault_config(vault).legacy_privacy


legacy_privacy = _legacy_legacy_privacy


def _legacy_privacy_level(memory: MemoryFile, legacy: str) -> str:
    """The level an exit acts on; a present but empty ``privacy`` is ``unknown``."""

    raw = memory.front.get("privacy")
    privacy = raw if isinstance(raw, str) else (None if raw is None else "")
    return effective_level(
        privacy,
        memory.tags(),
        present="privacy" in memory.front,
        legacy=legacy,
        sensitivity=memory.front.get("sensitivity"),
    )


privacy_level = _legacy_privacy_level


@dataclass(frozen=True, slots=True)
class Outgoing:
    """One memory that may be sent: id, tenant, the text to embed and its hash."""

    memory_id: str
    tenant: str
    text: str
    sha: str


def _catalog_admit_enabled() -> bool:
    """The catalog contract is an explicit rollout, never a default behavior change."""

    return os.environ.get("MEMFW_CATALOG_ADMIT_QDRANT") == "1"


def _catalog_profile(
    contract: Any, clearance: frozenset[str], *, include_change_events: bool = False
) -> Any:
    # Projection/build deliberately uses skip_privacy, not resolve-time clearance.
    return contract.AdmissionProfile(
        name="projection",
        stage="build",
        off_host=True,
        skip_privacy=tuple(sorted(REMOTE_CLEARANCE - clearance)),
        include_change_events=include_change_events,
    )


def _catalog_record(
    contract: Any, memory_id: str, memory: MemoryFile, tenant: str, level: str
) -> Any:
    return contract.ObjectRecord(
        ref=f"mem:{memory_id}",
        kind="memory",
        tenant=tenant,
        privacy=level,
        lifecycle=memory.text("lifecycle") or "active",
        tier=memory.text("tier") or "hot",
        is_stub=memory.text("is_stub").strip().lower() in {"1", "true", "yes"},
        join_status="ok",
        tags=tuple(memory.tags()),
    )


def outgoing(
    vault: Path,
    clearance: frozenset[str],
    skipped: dict[str, int],
    *,
    vault_config: AdapterVaultConfig | None = None,
    include_change_events: bool = False,
    accounting: dict[str, int] | None = None,
) -> Iterator[Outgoing]:
    """The memories ``clearance`` admits, in id order; counts the rest in ``skipped``.

    ``clearance`` must be within ``public``/``shared``: anything wider raises,
    so no caller can widen what leaves the machine. The opt-in catalog path uses
    the projection/build/off-host contract; the legacy predicate stays unchanged.
    """

    if not clearance or not clearance <= REMOTE_CLEARANCE:
        raise ValueError("only public and shared memories are ever sent")
    contract = import_module("memfw_catalog_contract") if _catalog_admit_enabled() else None
    profile = (
        _catalog_profile(contract, clearance, include_change_events=include_change_events)
        if contract is not None
        else None
    )
    legacy = legacy_privacy(vault) if vault_config is None else vault_config.legacy_privacy
    memory_documents = 0
    change_event_documents = 0
    vault_documents_considered = 0
    skipped_ce = 0
    saw_change_event = False
    for memory_id, memory in iter_memories(vault):
        if memory is None:
            skipped["unreadable"] = skipped.get("unreadable", 0) + 1
            continue
        change_event = is_change_event(memory)
        if change_event:
            saw_change_event = True
        level = privacy_level(memory, legacy)
        tenant = memory.text("tenant")
        if contract is not None and profile is not None:
            record = _catalog_record(contract, memory_id, memory, tenant, level)
            verdict = contract.admit(record, profile)
            if not verdict.kept:
                reason = verdict.reason or "missing_meta"
                if reason == "change_event":
                    # catalog-v1 judges kind right after tombstones, so the
                    # contract's own verdict decides; only the accounting is kept.
                    vault_documents_considered += 1
                    change_event_documents += 1
                    skipped_ce += 1
                    continue
                skipped[reason] = skipped.get(reason, 0) + 1
                continue
        elif level == "local-private" or not admits(clearance, level):
            skipped["privacy"] = skipped.get("privacy", 0) + 1
            continue
        vault_documents_considered += 1
        if change_event:
            change_event_documents += 1
            if not include_change_events:
                skipped_ce += 1
                continue
        else:
            memory_documents += 1
        text = f"{memory.text('title')}\n{memory.body}"
        digest = hashlib.sha256(f"{tenant}\0{text}".encode()).hexdigest()[:32]
        yield Outgoing(memory_id, tenant, text, digest)
    if change_event_documents > 0 or saw_change_event or include_change_events:
        skipped["change_event"] = skipped_ce
    if accounting is not None:
        accounting["memory_documents"] = memory_documents
        accounting["change_event_documents"] = change_event_documents
        accounting["vault_documents_considered"] = vault_documents_considered


__all__ = ["Outgoing", "legacy_privacy", "outgoing", "privacy_level", "vault_key"]

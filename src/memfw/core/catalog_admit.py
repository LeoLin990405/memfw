"""Thin mappings from MemFW documents to catalog-v1 records and profiles."""

from __future__ import annotations

from datetime import datetime
from importlib import import_module
from pathlib import Path
from typing import Any

from memfw_catalog_contract import AdmissionProfile, ObjectRecord, Tombstone

from .core.models import MemoryDocument


def object_record_from_document(
    document: MemoryDocument,
    *,
    legacy_privacy: str = "",
    tombstone: Tombstone | None = None,
    join_status: str = "ok",
) -> ObjectRecord:
    """Map every admission field without applying a rule of our own."""

    privacy = document.privacy if document.privacy is not None else legacy_privacy
    return ObjectRecord(
        ref=f"mem:{document.id}",
        kind="memory",
        tenant=document.tenant,
        source=document.source,
        privacy=privacy,
        sensitivity_private=False,
        status=document.status,
        lifecycle=getattr(document, "lifecycle", None),
        superseded_by=document.superseded_by,
        valid_from=document.valid_from,
        valid_to=document.valid_to,
        valid_until=getattr(document, "valid_until", None),
        created_at=document.created_at,
        tier=document.tier.value,
        is_stub=document.is_stub,
        layer=document.layer.value,
        version=document.version,
        lifecycle_join="",
        meta_valid_to=None,
        join_status=join_status,
        tags=tuple(document.tags),
        type=document.type,
        epistemic=document.epistemic,
        causal=document.causal,
        tombstone=tombstone,
    )


def object_record_from_metadata(
    memory_id: str,
    metadata: dict[str, Any],
    *,
    legacy_privacy: str = "",
    tombstone: Tombstone | None = None,
    join_status: str = "ok",
) -> ObjectRecord:
    """The same mapping for the stdlib readonly index's metadata dictionaries."""

    tags = metadata.get("tags")
    return ObjectRecord(
        ref=f"mem:{memory_id}",
        kind="memory",
        tenant=str(metadata.get("tenant") or ""),
        source=str(metadata.get("source") or ""),
        privacy=metadata.get("privacy") if metadata.get("privacy") is not None else legacy_privacy,
        sensitivity_private=bool(metadata.get("sensitivity_private", False)),
        sensitivity_class=metadata.get("sensitivity_class"),
        status=metadata.get("status", "unconfirmed"),
        lifecycle=metadata.get("lifecycle"),
        superseded_by=metadata.get("superseded_by"),
        valid_from=metadata.get("valid_from"),
        valid_to=metadata.get("valid_to"),
        valid_until=metadata.get("valid_until"),
        created_at=metadata.get("created_at"),
        tier=str(metadata.get("tier") or "hot"),
        is_stub=bool(metadata.get("is_stub", False)),
        layer=str(metadata.get("layer") or "current"),
        version=metadata.get("version"),
        lifecycle_join=metadata.get("lifecycle_join", ""),
        meta_valid_to=metadata.get("meta_valid_to"),
        join_status=join_status,
        tags=tuple(tags) if isinstance(tags, list) else (),
        type=metadata.get("type"),
        epistemic=metadata.get("epistemic"),
        causal=metadata.get("causal"),
        tombstone=tombstone,
    )


def compat_profile(
    *,
    tenant: str,
    clearance: frozenset[str],
    as_of: datetime | None = None,
    include_history: bool = False,
    check_privacy: bool = False,
) -> AdmissionProfile:
    """Compat settings only; no new lifecycle rule is introduced by this helper."""

    return AdmissionProfile(
        name="compat",
        tenant=tenant,
        clearance=clearance,
        as_of=as_of,
        include_history=include_history,
        check_privacy=check_privacy,
        check_status=False,
        drop_archived=False,
        temporal_mode="index",
        disputed_weight=1.0,
    )


def vault_content_head(root: Path) -> str:
    """QMD's content-head algorithm over vault memory bytes, without lifecycle metadata."""

    contract = import_module("memfw_catalog_contract")
    files = [
        (path.stem, path.read_bytes())
        for path in sorted((root / "memories").glob("*.md"))
        if path.is_file()
    ]
    return str(contract.authority_content_head(files, "unavailable"))

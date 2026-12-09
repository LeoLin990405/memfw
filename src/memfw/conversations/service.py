"""Wiring: build the share and the worker from a vault root and its vault.yaml."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Literal

from memfw.core.repository import Repository
from memfw.core.vault_yaml import VaultYamlSnapshot
from memfw.ports.claims import ClaimStager, ClaimVerifier

from .adapter import SqliteStoreSource, checked_location, store_ingestor, store_path
from .backends import (
    ModelBackend,
    cloud_enabled,
    configured_backend,
    configured_backfill_days,
    configured_replan_limit,
    conversation_labels,
)
from .policy import SharePolicy
from .share import ConversationShare, WorkingGraphLookup, list_timeout_ms
from .store import ConversationError, ConversationSource
from .worker import Budgets, ConversationWorker, Judge, WorkState, state_path


def read_config(root: Path | None) -> tuple[dict[str, Any], Path | None]:
    """``(config, vault_root)``; an absent root means an empty config."""

    if root is None:
        return {}, None
    repository = Repository(Path(root))
    if not repository.config_path.exists():
        raise ConversationError("vault root has no vault.yaml")
    return repository.read_config(), repository.root


def open_share(
    root: Path | None,
    caller: str,
    *,
    source: ConversationSource | None = None,
    store: Path | None = None,
    embedder: Any = None,
    state: Path | Literal[False] | None = None,
    vault_yaml: VaultYamlSnapshot | None = None,
    working_graph: WorkingGraphLookup | None = None,
) -> ConversationShare:
    """The share as ``caller`` sees it.

    ``embedder`` (an embedding provider, the runtime's one) serves only the
    ``two_stage`` search's semantic list. ``state`` is the worker state that
    supplies model summaries and session tags: ``None`` (default) the one
    ``vault.yaml`` names, a path that file as given, and ``False`` none (no
    file outside ``root`` and ``source`` is read).
    """

    if vault_yaml is None:
        config, vault = read_config(root)
    else:
        config = Repository._validate_config_mapping(vault_yaml.checked_config())
        vault = root
    policy = SharePolicy.from_config(config)
    if source is None:
        db = checked_location(store, config, vault=vault) if store else None
        source = SqliteStoreSource(db or store_path(config, vault=vault))
    work = (
        None
        if state is False
        else WorkState(state if state is not None else state_path(config, vault=vault))
    )
    return ConversationShare(
        source,
        policy,
        caller,
        summaries=work.session_summary if work is not None else None,
        labels=work,
        embedder=embedder,
        embed_cloud=_cloud(config) if embedder is not None else False,
        working_graph=working_graph,
        list_timeout_ms=list_timeout_ms(config),
    )


def _cloud(config: dict[str, Any]) -> bool:
    """``conversations.cloud``; a malformed value counts as off (fail closed)."""

    try:
        return cloud_enabled(config)
    except ConversationError:
        return False


def open_worker(
    root: Path | None,
    *,
    backend: ModelBackend | None = None,
    backend_spec: str | None = None,
    store: Path | None = None,
    state: Path | None = None,
    ingest: bool = True,
    judge: Judge | None = None,
    verifier: ClaimVerifier | None = None,
    stager: ClaimStager | None = None,
    settled_minutes: float | None = None,
    backfill_days: float | None = None,
    **budgets: Any,
) -> ConversationWorker:
    """The worker for ``root``; a vault root needs ``stager`` and ``verifier`` (or
    ``judge``), injected by the caller (``memfw conversations work`` passes
    :mod:`memfw.dream.claims`). ``settled_minutes`` makes the run's ingest a
    settled one (``history ingest --settled-minutes``). ``backend=None`` takes the
    one ``vault.yaml`` names under ``conversations`` (extractive when it names none;
    a refused one gives a degraded run, see :func:`~.backends.configured_backend`)."""

    config, vault = read_config(root)
    policy = SharePolicy.from_config(config)
    language, vocab = conversation_labels(config)
    db = checked_location(store, config, vault=vault) if store else store_path(config, vault=vault)
    work = WorkState(
        checked_location(state, config, vault=vault) if state else state_path(config, vault=vault)
    )
    # The store's own ``conversation_optout`` applies inside its ingest (and the
    # share policy reads the same list), so nothing is skipped here.
    ingestor = store_ingestor(config, db, settled_minutes=settled_minutes) if ingest else None
    if backend is None:
        backend = configured_backend(config)
        backend_spec = (config.get("conversations") or {}).get("backend")
    return ConversationWorker(
        SqliteStoreSource(db),
        work,
        backend=backend,
        backend_spec=backend_spec,
        policy=policy,
        budgets=Budgets.from_config(config, **budgets),
        ingestor=ingestor,
        vault=vault,
        judge=judge,
        verifier=verifier,
        stager=stager,
        backfill_days=(
            configured_backfill_days(config) if backfill_days is None else backfill_days
        ),
        replan_limit=configured_replan_limit(config),
        summary_language=language,
        project_vocab=vocab,
    )

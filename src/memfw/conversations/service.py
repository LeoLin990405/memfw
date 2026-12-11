"""Wiring: build the share and the worker from a vault root and its vault.yaml."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any, Literal

from memfw.core.repository import Repository
from memfw.core.vault_yaml import VaultYamlSnapshot, read_vault_yaml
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

_MONEY_OPTION_KEYS = ("price_in_per_mtok", "price_out_per_mtok", "max_run_cost_usd")


# Not a decimal spelling. The adapter rejects it with bad_option.
_DISK_FLOAT_MONEY = "bad-float"


def _pass_conversation_money(
    config: dict[str, Any], overrides: dict[str, str] | None = None
) -> dict[str, Any]:
    """Copy conversation prices and the cost cap without calling ``float``.

    ``overrides`` comes from the YAML graph, not from the constructed dict.
    A directly written implicit number is the scalar's original text. A value
    brought in by a merge or an alias, a value that is also used elsewhere, an
    explicit YAML tag (including ``!``), or a price written inside an
    ``options`` or ``conversations`` anchor that something else references, is
    the token ``bad-float``. A ``float``
    that still arrives, with no override, is that same refusal. An in-process
    ``int`` is exact, so it is passed as its decimal spelling. ``bool`` is not
    an integer amount.
    """

    section = config.get("conversations")
    if not isinstance(section, dict):
        return config
    options = section.get("options")
    if not isinstance(options, dict):
        return config
    passed = dict(options)
    for key in _MONEY_OPTION_KEYS:
        if key not in passed:
            continue
        if overrides is not None and key in overrides:
            passed[key] = overrides[key]
            continue
        value = passed[key]
        if isinstance(value, str):
            passed[key] = value.strip()
        elif isinstance(value, bool):
            passed[key] = value
        elif isinstance(value, int):
            passed[key] = str(value)
        elif isinstance(value, Decimal):
            passed[key] = value
        elif isinstance(value, float):
            passed[key] = _DISK_FLOAT_MONEY
    copied = dict(config)
    copied["conversations"] = {**section, "options": passed}
    return copied


def _config_from_snapshot(snapshot: VaultYamlSnapshot) -> dict[str, Any]:
    """Validate one snapshot and apply the money spellings parsed with it."""

    config = Repository._validate_config_mapping(snapshot.checked_config())
    return _pass_conversation_money(config, snapshot.money_overrides)


def read_config(root: Path | None) -> tuple[dict[str, Any], Path | None]:
    """``(config, vault_root)``; an absent root means an empty config."""

    if root is None:
        return {}, None
    repository = Repository(Path(root))
    if not repository.config_path.exists():
        raise ConversationError("vault root has no vault.yaml")
    # One snapshot: the bytes, the constructed mapping, and the money
    # spellings. A second read of vault.yaml would race a concurrent write.
    return _config_from_snapshot(read_vault_yaml(repository.root)), repository.root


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
        config = _config_from_snapshot(vault_yaml)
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

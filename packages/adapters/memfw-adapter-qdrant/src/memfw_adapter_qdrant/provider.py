"""``QdrantProvider``: semantic recall from a Qdrant service (HTTP, loopback by default).

A ``RecallProvider`` (``memfw.ports``): it embeds the query with memfw's own
embedder (``embed``), asks Qdrant for the nearest points of this vault, this
embedder and the caller's tenant, and returns ``memory_id`` refs with
Qdrant's scores and ``why: semantic``. The request asks for the reference
fields only (``with_payload: ["memory_id", "tenant", "vault", "embedder"]``)
and no vectors (``with_vector: false``); the response is data, and a point
that does not carry a valid id of the caller's tenant, this vault and this
embedder is dropped.

What Qdrant holds comes from ``sync`` (``memfw-adapter-qdrant sync``): only
memories whose privacy level the ``clearance`` admits, and ``clearance`` can
never include ``local-private`` (refused at construction), so a
``local-private`` memory is never sent to the service. Lifecycle, validity,
``as_of`` and source are the coordinator's policy.

Settings (``vault.yaml`` ``runtime.recall.adapters[].options``; the runtime
adds ``vault`` and ``embedder``):

``url``
    The Qdrant REST endpoint (default ``http://127.0.0.1:6333``). A host that
    is not loopback is refused unless ``allow_remote: true``.
``collection``
    Collection name (default ``memfw``); one collection may serve several
    vaults, each point carries its vault key.
``api_key_env``
    Name of the environment variable holding the API key (none by default);
    the key itself is never a setting.
``clearance``
    ``public``, ``shared`` or both (default ``public,shared``).
``include_change_events``
    Whether ``sync`` sends operational change-event documents (default ``false``).
``timeout_seconds``
    Per-request timeout (default 2.0).
``embedding_timeout_seconds``
    Timeout of one embedding request, in (0, 600] (default
    ``MEMFW_EMBEDDING_TIMEOUT``, else 30). Used by the adapter's own embedder
    (built from ``MEMFW_EMBEDDING_*``) for ``sync``; a search embeds its query
    with the same object but never longer than before (``min(timeout,
    max(budget.timeout_seconds, 30))``). An embedder the runtime injects
    keeps its own timeout.
``embedding_batch_size``
    Texts per embedding request and memories per ``sync`` upsert, in [1, 256]
    (default ``MEMFW_EMBEDDING_BATCH_SIZE``, else 16). Neither setting changes
    a vector or the fingerprint.
``name``
    Provider name (default ``qdrant``).
``vault_id``
    What the points of this vault are keyed by. Default: ``vault_id`` from
    ``vault.yaml`` when it has one, else the vault's resolved path on this
    host. **Required with** ``allow_remote``: a remote collection may be shared
    by several hosts, and a path is only unique on one.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import sqlite3
import threading
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from importlib import import_module
from pathlib import Path
from typing import Any, Final
from urllib.parse import urlsplit

from ._ports import (
    MEMORY_ID_RE,
    REMOTE_CLEARANCE,
    AdapterSpec,
    AdapterVaultConfig,
    Availability,
    Candidate,
    ProviderUnavailable,
    RecallBudget,
    VaultConfigReadError,
    check_name,
)
from .embed import (
    DEFAULT_TIMEOUT,
    EmbedderError,
    EnvEmbedder,
    check_batch_size,
    check_timeout,
    dimension_of,
    embedder_from_env,
    embedder_view_of,
    fingerprint_enabled,
    fingerprint_of,
)
from .http import QdrantClient, QdrantError, check_base_url, collection_path, is_loopback_host
from .vault import check_vault_id, configured_vault_id, load_vault_config, points_key

__version__ = "0.1.3"
#: The Qdrant server line this adapter is pinned to (REST API, recorded fixtures).
SERVER_SERIES: Final = "1.20"
#: The exact server release the fixtures were taken from.
SERVER_VERSION: Final = "1.20.2"
#: The Python client's licence was checked (Apache-2.0); the adapter speaks REST itself.
NAME: Final = "qdrant"
DEFAULT_URL: Final = "http://127.0.0.1:6333"
DEFAULT_COLLECTION: Final = "memfw"
DEFAULT_CLEARANCE: Final = "public,shared"
MAX_QUERY_CHARS: Final = 512
#: The payload fields a search asks for: references only.
SEARCH_PAYLOAD: Final = ("memory_id", "tenant", "vault", "embedder")
PROJECTION_SEARCH_PAYLOAD: Final = (
    "kind",
    "ref",
    "memory_id",
    "tenant",
    "vault",
    "embedder",
    "sha",
)
_FINGERPRINT_COLLECTION = re.compile(r"^memfw-[0-9a-f]{64}$")
#: How long a successful availability check is reused, in seconds.
AVAILABILITY_TTL: Final = 30.0
KNOWN: Final = frozenset(
    {
        "vault",
        "embedder",
        "tombstones",
        "url",
        "collection",
        "api_key_env",
        "allow_remote",
        "clearance",
        "include_change_events",
        "timeout_seconds",
        "embedding_timeout_seconds",
        "embedding_batch_size",
        "name",
        "vault_id",
        "verify_embedder_fingerprint",
        "expected_embedder_fingerprint",
        "embedder_version",
    }
)
_COLLECTION = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]{0,63}$")
_FINGERPRINT_RE = re.compile(r"^[A-Za-z0-9._:-]{1,64}$")


def _resolve_vault_root(vault: Path) -> Path:
    try:
        return vault.expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        raise VaultConfigReadError("config_unreadable") from None


@dataclass(frozen=True, slots=True)
class Settings:
    """Checked settings (see the module docstring)."""

    vault: Path
    url: str = DEFAULT_URL
    collection: str = DEFAULT_COLLECTION
    api_key_env: str = ""
    allow_remote: bool = False
    clearance: frozenset[str] = REMOTE_CLEARANCE
    timeout_seconds: float = 2.0
    name: str = NAME
    #: Operator-chosen vault id; required with ``allow_remote`` (see ``points_key``).
    vault_id: str = ""
    #: Embedding request timeout / batch size; None: environment, else 30 s / 16.
    embedding_timeout_seconds: float | None = None
    embedding_batch_size: int | None = None
    verify_embedder_fingerprint: bool = False
    expected_embedder_fingerprint: str = ""
    embedder_version: str = ""
    include_change_events: bool = False
    #: Whether the operator explicitly named a collection (including legacy ``memfw``).
    collection_explicit: bool = False
    vault_config: AdapterVaultConfig | None = field(default=None, repr=False, compare=False)
    _vault_id_inferred: bool = field(default=False, repr=False, compare=False)

    @classmethod
    def from_mapping(
        cls, settings: Mapping[str, Any], *, vault_config: AdapterVaultConfig | None = None,
    ) -> Settings:
        unknown = sorted(set(settings) - KNOWN)
        if unknown:
            raise ValueError("unknown qdrant settings: " + ", ".join(unknown))
        if "api_key" in settings:  # pragma: no cover - caught as unknown above
            raise ValueError("the API key comes from api_key_env only")
        vault = settings.get("vault")
        if not isinstance(vault, (str, Path)) or not str(vault).strip():
            raise ValueError("qdrant needs a vault path")
        allow_remote = settings.get("allow_remote", False)
        if not isinstance(allow_remote, bool):
            raise ValueError("allow_remote must be true or false")
        include_change_events = settings.get("include_change_events", False)
        if not isinstance(include_change_events, bool):
            raise ValueError("include_change_events must be true or false")
        url = check_base_url(str(settings.get("url", DEFAULT_URL)), allow_remote=allow_remote)
        collection = settings.get("collection", DEFAULT_COLLECTION)
        collection_ok = isinstance(collection, str) and (
            _COLLECTION.fullmatch(collection)
            or (fingerprint_enabled() and _FINGERPRINT_COLLECTION.fullmatch(collection))
        )
        if not collection_ok:
            if fingerprint_enabled():
                raise ValueError("collection must be a legacy name or memfw-<full64> when enabled")
            raise ValueError("collection must be 1-64 letters, digits, _ or -")
        api_key_env = settings.get("api_key_env", "")
        if not isinstance(api_key_env, str) or (
            api_key_env and not _ENV_NAME.fullmatch(api_key_env)
        ):
            raise ValueError("api_key_env must name an environment variable")
        if api_key_env and not url.startswith("https://") and not is_loopback_url(url):
            raise ValueError("an API key is sent to a remote Qdrant over https only")
        raw = settings.get("clearance", DEFAULT_CLEARANCE)
        if not isinstance(raw, str):
            raise ValueError("clearance must be a comma separated string")
        levels = frozenset(token.strip().lower() for token in raw.split(",") if token.strip())
        if "local-private" in levels:
            raise ValueError("local-private memories are never sent to Qdrant")
        if not levels or not levels <= REMOTE_CLEARANCE:
            raise ValueError("clearance must name public, shared or both")
        timeout = settings.get("timeout_seconds", 2.0)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)):
            raise ValueError("timeout_seconds must be a number")
        if not math.isfinite(timeout) or not 0 < timeout <= 60:
            raise ValueError("timeout_seconds must be in (0, 60]")
        embedding_timeout = settings.get("embedding_timeout_seconds")
        if embedding_timeout is not None:
            embedding_timeout = check_timeout(embedding_timeout)
        embedding_batch = settings.get("embedding_batch_size")
        if embedding_batch is not None:
            embedding_batch = check_batch_size(embedding_batch)
        name = settings.get("name", NAME)
        if not isinstance(name, str):
            raise ValueError("name must be a string")
        root = _resolve_vault_root(Path(vault))
        if vault_config is None:
            vault_config = load_vault_config(root)
        vault_id = settings.get("vault_id")
        inferred_vault_id = vault_id is None
        if vault_id is None:
            vault_id = configured_vault_id(vault_config)
        elif vault_id != "":
            vault_id = check_vault_id(vault_id)
        if allow_remote and not vault_id:
            raise ValueError(
                "a remote Qdrant needs vault_id (several hosts may share the collection)"
            )
        verify_embedder_fingerprint = settings.get("verify_embedder_fingerprint", False)
        if not isinstance(verify_embedder_fingerprint, bool):
            raise ValueError("verify_embedder_fingerprint must be true or false")
        expected_embedder_fingerprint = settings.get("expected_embedder_fingerprint", "")
        if not isinstance(expected_embedder_fingerprint, str) or (
            expected_embedder_fingerprint
            and not _FINGERPRINT_RE.fullmatch(expected_embedder_fingerprint)
        ):
            raise ValueError("expected_embedder_fingerprint must be 1-64 of [A-Za-z0-9._:-]")
        raw_embedder_version = settings.get("embedder_version", "")
        if not isinstance(raw_embedder_version, str):
            raise ValueError("embedder_version must be a string")
        if any(ord(ch) < 32 or ord(ch) == 127 or ch == "|" for ch in raw_embedder_version):
            raise ValueError("embedder_version must not contain control characters or '|'")
        embedder_version = raw_embedder_version.strip()
        if len(embedder_version) > 64:
            raise ValueError("embedder_version must be at most 64 characters")
        return cls(
            vault=root,
            url=url,
            collection=collection,
            api_key_env=api_key_env,
            allow_remote=allow_remote,
            clearance=levels,
            timeout_seconds=float(timeout),
            name=check_name(name, what="provider"),
            vault_id=str(vault_id),
            embedding_timeout_seconds=embedding_timeout,
            embedding_batch_size=embedding_batch,
            verify_embedder_fingerprint=verify_embedder_fingerprint,
            expected_embedder_fingerprint=expected_embedder_fingerprint,
            embedder_version=embedder_version,
            include_change_events=include_change_events,
            collection_explicit="collection" in settings,
            vault_config=vault_config,
            _vault_id_inferred=inferred_vault_id,
        )

    def checked_vault_config(self, accepted: AdapterVaultConfig | None) -> AdapterVaultConfig:
        """Use the supplied config or capture the current one for this namespace."""

        if accepted is None:
            accepted = load_vault_config(self.vault)
        if self._vault_id_inferred and configured_vault_id(accepted) != self.vault_id:
            # Recreate a provider whose inferred UUID has changed.
            raise VaultConfigReadError("config_unreadable")
        return accepted

def is_loopback_url(url: str) -> bool:
    return is_loopback_host(urlsplit(url).hostname)


def tenant_filter(vault: str, embedder: str, tenant: str) -> dict[str, Any]:
    """Points of this vault, this embedder and exactly this tenant."""

    return {
        "must": [
            {"key": "vault", "match": {"value": vault}},
            {"key": "embedder", "match": {"value": embedder}},
            {"key": "tenant", "match": {"value": tenant}},
        ]
    }


def kind_filter(vault: str, embedder: str, tenant: str, kind: str) -> dict[str, Any]:
    """The complete isolation filter used by every admitted-kind query."""

    found = tenant_filter(vault, embedder, tenant)
    found["must"].append({"key": "kind", "match": {"value": kind}})
    return found


def server_supported(version: Any) -> bool:
    return isinstance(version, str) and (
        version == SERVER_SERIES or version.startswith(SERVER_SERIES + ".")
    )


def _unavailable(code: str) -> ProviderUnavailable:
    """Construct ``ProviderUnavailable`` with ``code``, compatible pre/post ports update."""

    try:
        return ProviderUnavailable(code, code=code)  # type: ignore[call-arg, unused-ignore]
    except TypeError:
        exc = ProviderUnavailable(code)
        exc.code = code  # type: ignore[attr-defined, unused-ignore]
        return exc


def _collection_vector_size(info: Any) -> int | None:
    if not isinstance(info, dict):
        return None
    config = info.get("config")
    params = config.get("params") if isinstance(config, dict) else None
    vectors = params.get("vectors") if isinstance(params, dict) else None
    size = vectors.get("size") if isinstance(vectors, dict) else None
    return size if isinstance(size, int) and not isinstance(size, bool) else None


TOMBSTONE_REASONS: Final = frozenset({"deleted", "forgotten", "private", "retired"})


def _checked_tombstones(values: Iterable[Any] | None) -> tuple[Any, ...]:
    if values is None:
        return ()
    items = tuple(values)
    if not items:
        return ()
    Tombstone = import_module("memfw_catalog_contract").Tombstone
    checked = []
    for value in items:
        try:
            stone = value if isinstance(value, Tombstone) else Tombstone(**dict(value))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid tombstone: {exc}") from exc
        if stone.reason not in TOMBSTONE_REASONS:
            allowed = ", ".join(sorted(TOMBSTONE_REASONS))
            raise ValueError(f"tombstone reason must be one of: {allowed}")
        ref = str(stone.ref)
        if ref.startswith("mem:"):
            pass
        elif fingerprint_enabled() and ref.startswith("concept:"):
            if not re.fullmatch(r"concept:[A-Za-z0-9][A-Za-z0-9_.:-]{0,511}", ref):
                raise ValueError("tombstone ref must be a canonical concept OID")
        elif fingerprint_enabled() and ref.startswith("kh:"):
            contract = import_module("memfw_catalog_contract")
            parsed = contract.parse_object_ref(ref)
            if parsed is None or parsed.kind != "note":
                raise ValueError("tombstone ref must be a contained note ref")
        else:
            raise ValueError("tombstone ref must be a memory ref")
        checked.append(stone)
    return tuple(checked)


def _read_catalog_tombstones() -> tuple[dict[str, Any], ...]:
    """Read every active tombstone without creating or modifying the catalogue."""

    database = os.environ.get("MEMFW_CATALOG_DB")
    if not database:
        return ()
    path = Path(database).expanduser().absolute()
    if path.is_symlink():
        raise ValueError("cannot read catalog tombstones: database is a symlink")
    try:
        connection = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        try:
            rows = connection.execute(
                "SELECT ref, reason, time FROM tombstones ORDER BY ref, time, reason"
            ).fetchall()
        finally:
            connection.close()
    except (OSError, sqlite3.Error) as exc:
        raise ValueError("cannot read catalog tombstones") from exc
    return tuple({"ref": ref, "reason": reason, "time": stamp} for ref, reason, stamp in rows)


def _factory_tombstones(settings: Mapping[str, Any]) -> Iterable[Any] | None:
    configured = settings.get("tombstones")
    if not os.environ.get("MEMFW_CATALOG_DB") or (
        os.environ.get("MEMFW_CATALOG_ADMIT_QDRANT") != "1"
        and not fingerprint_enabled()
    ):
        return configured
    catalog = _read_catalog_tombstones()
    if configured is None:
        return catalog
    return (*tuple(configured), *catalog)


@dataclass(frozen=True)
class _CatalogAdmission:
    """One search's contract, latest active tombstones and recall profile."""

    contract: Any
    tombstones: Mapping[str, Any]
    profile: Any


def _catalog_tombstones(contract: Any) -> dict[str, Any]:
    """Load the newest active marker per ref without creating or writing the catalog."""

    latest: dict[str, Any] = {}
    for values in _read_catalog_tombstones():
        marker = contract.Tombstone(**values)
        key = str(marker.ref)
        previous = latest.get(key)
        if previous is None or marker.time >= previous.time:
            latest[key] = marker
    return latest


def _catalog_admission(tenant: str) -> _CatalogAdmission:
    """Build the opt-in admission view; the legacy path never imports the contract."""

    contract = import_module("memfw_catalog_contract")
    profile = contract.AdmissionProfile(
        name="compat",
        tenant=tenant,
        clearance=frozenset({"none"}),
        check_privacy=False,
        check_status=False,
        drop_archived=False,
        temporal_mode="index",
    )
    return _CatalogAdmission(contract, _catalog_tombstones(contract), profile)


class QdrantProvider:
    """Semantic recall from Qdrant over the memories ``sync`` wrote there."""

    lexical = False

    def __init__(
        self,
        settings: Settings,
        *,
        embedder: Any = None,
        tombstones: Iterable[Any] | None = None,
        recall_vault_config: AdapterVaultConfig | None = None,
    ) -> None:
        root = _resolve_vault_root(settings.vault)
        self.settings = settings if root == settings.vault else replace(settings, vault=root)
        self.name = settings.name
        self.root = root
        self.embedder = embedder
        self._recall_vault_config = recall_vault_config
        self.tombstones = _checked_tombstones(tombstones)
        self.vault_key = points_key(self.root, settings.vault_id)
        self.fingerprint_enabled = fingerprint_enabled()
        self.embedder_view = (
            embedder_view_of(embedder)
            if self.fingerprint_enabled and embedder is not None
            else None
        )
        self._canonical_fingerprint = (
            self.embedder_view.fingerprint if self.embedder_view is not None else ""
        )
        self.projection_collection = (
            self.embedder_view.collection
            if self.embedder_view is not None
            and not settings.collection_explicit
            and settings.collection == DEFAULT_COLLECTION
            else settings.collection
        )
        key = os.environ.get(settings.api_key_env) if settings.api_key_env else None
        self.client = QdrantClient(
            settings.url, api_key=key or None, timeout=settings.timeout_seconds
        )
        self._checked_at: float | None = None
        self._checked_fingerprint: str = ""
        self._checked_dimension: int = 0
        self._lock = threading.Lock()
        self.projection_version = self._compute_projection_version()

    def __repr__(self) -> str:
        return f"QdrantProvider({self.settings.url!r}, collection={self.settings.collection!r})"

    @property
    def fail_closed_on_embedder_mismatch(self) -> bool:
        return bool(self.fingerprint_enabled)

    def _compute_projection_version(self) -> str:
        if self.embedder is None:
            return ""
        if self.fingerprint_enabled:
            return f"qdrant-{self._canonical_fingerprint}" if self._canonical_fingerprint else ""
        try:
            dimension_of(self.embedder)
            return f"qdrant-{self.embedder_fingerprint()}"
        except EmbedderError:
            return ""

    def embedder_fingerprint(self) -> str:
        """Legacy 16-hex marker; deliberately unchanged for the default path."""

        if self.embedder is None:
            return ""
        version = self.settings.embedder_version
        if version and getattr(self.embedder, "model_version", "") != version:
            base = fingerprint_of(self.embedder)
            return hashlib.sha256(f"{base}|{version}".encode()).hexdigest()[:16]
        return fingerprint_of(self.embedder)

    def invalidate_availability_cache(self) -> None:
        with self._lock:
            self._checked_at = None
            self._checked_fingerprint = ""
            self._checked_dimension = 0

    def canonical_embedder_fingerprint(self) -> str:
        return self._canonical_fingerprint

    def projection_dimension(self) -> int:
        if self.embedder_view is not None:
            return self.embedder_view.dimension
        return dimension_of(self.embedder)

    def projection_texts(self, texts: Sequence[str], *, role: str) -> list[str]:
        if self.embedder_view is not None:
            return self.embedder_view.texts(texts, role=role)
        # Rev37 never changes the legacy input bytes, even if the env changes later.
        return list(texts)

    def require_projection_execution(self) -> None:
        """Reject a mutable execution object that no longer matches the frozen view."""

        if self.embedder_view is None:
            return
        try:
            matches = self.embedder_view.matches_execution(self.embedder)
        except Exception:  # the execution-identity boundary fails closed
            matches = False
        if not matches:
            raise ProviderUnavailable("embedder_mismatch")

    def require_projection_embedder(self) -> None:
        """Fail closed before any vector input or mutation when the collection disagrees."""

        if not self.fingerprint_enabled:
            return
        configured = self.settings.collection
        collection_fingerprint = (
            self._canonical_fingerprint
            if not self.settings.collection_explicit and configured == DEFAULT_COLLECTION
            else configured[6:]
            if _FINGERPRINT_COLLECTION.fullmatch(configured)
            else ""
        )
        reason = import_module("memfw_catalog_contract").check_embedder(
            self._canonical_fingerprint, collection_fingerprint
        )
        if reason is not None:
            raise ProviderUnavailable(reason)

    # --- RecallProvider -------------------------------------------------------

    def available(self, *, vault_config: AdapterVaultConfig | None = None) -> Availability:
        """Cheap checks first; then the server's version and the collection (cached 30 s)."""

        try:
            config = self.settings.checked_vault_config(vault_config or self._recall_vault_config)
        except VaultConfigReadError:
            self.invalidate_availability_cache()
            return Availability.missing("config_error")
        if config.generation is None:
            self.invalidate_availability_cache()
            return Availability.missing("no_vault")
        if self.embedder is None:
            self.invalidate_availability_cache()
            self.projection_version = ""
            return Availability.missing("no_embedder")
        if self.fingerprint_enabled:
            try:
                self.require_projection_embedder()
            except ProviderUnavailable as exc:
                self.invalidate_availability_cache()
                return Availability.missing(str(exc))
        try:
            fingerprint = (
                self.canonical_embedder_fingerprint()
                if self.fingerprint_enabled
                else self.embedder_fingerprint()
            )
            dim = self.projection_dimension()
        except EmbedderError as exc:
            self.invalidate_availability_cache()
            self.projection_version = ""
            return Availability.missing(exc.code)
        self.projection_version = f"qdrant-{fingerprint}"
        if (
            self.settings.verify_embedder_fingerprint
            and self.settings.expected_embedder_fingerprint
            and fingerprint != self.settings.expected_embedder_fingerprint
        ):
            self.invalidate_availability_cache()
            return Availability.missing("embedder_mismatch")
        with self._lock:
            if (
                self._checked_at is not None
                and self._checked_fingerprint == fingerprint
                and self._checked_dimension == dim
                and time.monotonic() - self._checked_at < AVAILABILITY_TTL
            ):
                return Availability.ok()
        timeout = min(self.settings.timeout_seconds, 1.0)
        try:
            info = self.client.call("GET", "/", timeout=timeout, envelope=False)
            if not server_supported(info.get("version")):
                self.invalidate_availability_cache()
                return Availability.missing("unsupported_version")
            if not self.settings.verify_embedder_fingerprint:
                exists = self.client.call(
                    "GET", collection_path(self.projection_collection, "/exists"), timeout=timeout
                )
                if not isinstance(exists, dict) or exists.get("exists") is not True:
                    self.invalidate_availability_cache()
                    return Availability.missing("no_collection")
            else:
                collection_info = self.client.call(
                    "GET",
                    collection_path(self.projection_collection),
                    timeout=timeout,
                    allow_missing=True,
                )
                if collection_info is None:
                    self.invalidate_availability_cache()
                    return Availability.missing("no_collection")
                if _collection_vector_size(collection_info) != dim:
                    self.invalidate_availability_cache()
                    return Availability.missing("embedder_mismatch")
                scroll = self.client.call(
                    "POST",
                    collection_path(self.projection_collection, "/points/scroll"),
                    {
                        "limit": 1,
                        "filter": {
                            "must": [{"key": "vault", "match": {"value": self.vault_key}}],
                            "must_not": [{"key": "embedder", "match": {"value": fingerprint}}],
                        },
                        "with_payload": False,
                        "with_vector": False,
                    },
                    timeout=timeout,
                )
                if not isinstance(scroll, dict) or not isinstance(scroll.get("points"), list):
                    self.invalidate_availability_cache()
                    return Availability.missing("bad_response")
                if scroll["points"]:
                    self.invalidate_availability_cache()
                    return Availability.missing("embedder_mismatch")
        except QdrantError as exc:
            self.invalidate_availability_cache()
            return Availability.missing(exc.code)
        with self._lock:
            self._checked_at = time.monotonic()
            self._checked_fingerprint = fingerprint
            self._checked_dimension = dim
        return Availability.ok()

    def search(
        self,
        query: str,
        *,
        limit: int,
        budget: RecallBudget,
        tenant: str,
        as_of: datetime | None,
    ) -> Sequence[Candidate]:
        """At most ``limit`` (and ``budget.max_candidates``) ids of ``tenant``, nearest first."""

        del as_of
        if not isinstance(query, str) or len(query) > MAX_QUERY_CHARS:
            raise ValueError("query must be a string of at most 512 characters")
        cap = min(int(limit), budget.max_candidates)
        if cap < 1 or not query.strip():
            return []
        try:
            self.settings.checked_vault_config(self._recall_vault_config)
        except VaultConfigReadError:
            self.invalidate_availability_cache()
            raise _unavailable("config_error") from None
        if self.embedder is None:
            self.projection_version = ""
            raise _unavailable("no_embedder")
        if self.fingerprint_enabled:
            try:
                self.require_projection_embedder()
            except ProviderUnavailable:
                self.invalidate_availability_cache()
                raise
        try:
            expected_dim = self.projection_dimension()
            fingerprint = (
                self.canonical_embedder_fingerprint()
                if self.fingerprint_enabled
                else self.embedder_fingerprint()
            )
        except EmbedderError as exc:
            self.invalidate_availability_cache()
            self.projection_version = ""
            raise _unavailable(exc.code) from None
        self.projection_version = f"qdrant-{fingerprint}"
        if (
            self.settings.verify_embedder_fingerprint
            and self.settings.expected_embedder_fingerprint
            and fingerprint != self.settings.expected_embedder_fingerprint
        ):
            self.invalidate_availability_cache()
            raise _unavailable("embedder_mismatch")
        catalog: _CatalogAdmission | None = None
        if os.environ.get("MEMFW_CATALOG_ADMIT_QDRANT") == "1" and os.environ.get(
            "MEMFW_CATALOG_DB"
        ):
            try:
                catalog = _catalog_admission(tenant)
            except (
                ImportError,
                OSError,
                RuntimeError,
                TypeError,
                ValueError,
                UnicodeError,
                OverflowError,
                sqlite3.Error,
            ):
                raise ProviderUnavailable("catalog_admission_unavailable") from None
        prepared = self.projection_texts([query], role="query")
        try:
            self.require_projection_execution()
        except ProviderUnavailable:
            self.invalidate_availability_cache()
            raise
        started = time.monotonic()
        try:
            if isinstance(self.embedder, EnvEmbedder):
                # A long sync timeout must not pin the worker: never wait for the query
                # embedding longer than the default 30 s (or a larger budget). Not the
                # budget itself: a cold model on a slow host needs time to load.
                (vector,) = self.embedder.embed(
                    prepared,
                    role="query",
                    timeout=min(
                        self.embedder.timeout, max(budget.timeout_seconds, DEFAULT_TIMEOUT)
                    ),
                )
            else:  # an injected embedder: its own timeout, called exactly as before
                (vector,) = self.embedder.embed(prepared, role="query")
        except EmbedderError as exc:
            self.invalidate_availability_cache()
            raise _unavailable(exc.code) from None
        except TimeoutError:
            self.invalidate_availability_cache()
            raise _unavailable("embedding_timeout") from None
        except (RuntimeError, OSError):
            self.invalidate_availability_cache()
            raise _unavailable("embedding_unreachable") from None
        if len(vector) != expected_dim:
            self.invalidate_availability_cache()
            raise _unavailable("embedding_bad_response")
        if self.settings.verify_embedder_fingerprint:
            remaining = min(self.settings.timeout_seconds, float(budget.timeout_seconds)) - (
                time.monotonic() - started
            )
            if remaining <= 0:
                self.invalidate_availability_cache()
                raise _unavailable("timeout")
            timeout = remaining
        else:
            timeout = min(self.settings.timeout_seconds, max(0.1, float(budget.timeout_seconds)))
        body = {
            "query": [float(value) for value in vector],
            "limit": cap,
            "filter": (
                kind_filter(self.vault_key, fingerprint, tenant, "memory")
                if self.fingerprint_enabled
                else tenant_filter(self.vault_key, fingerprint, tenant)
            ),
            "with_payload": list(
                PROJECTION_SEARCH_PAYLOAD if self.fingerprint_enabled else SEARCH_PAYLOAD
            ),
            "with_vector": False,
        }
        try:
            result = self.client.call(
                "POST",
                collection_path(self.projection_collection, "/points/query"),
                body,
                timeout=timeout,
            )
        except QdrantError as exc:
            self.invalidate_availability_cache()
            raise _unavailable(exc.code) from None
        points = result.get("points") if isinstance(result, dict) else None
        out: list[Candidate] = []
        seen: set[str] = set()
        for point in points if isinstance(points, list) else []:
            if not isinstance(point, dict):
                continue
            payload = point.get("payload")
            score = point.get("score")
            if not isinstance(payload, dict):
                continue
            if (
                self.settings.verify_embedder_fingerprint
                and payload.get("vault") == self.vault_key
                and payload.get("embedder") != fingerprint
            ):
                self.invalidate_availability_cache()
                raise _unavailable("embedder_mismatch")
            if isinstance(score, bool):
                continue
            memory_id = payload.get("memory_id")
            if not isinstance(memory_id, str) or not MEMORY_ID_RE.fullmatch(memory_id):
                continue
            if (
                payload.get("tenant") != tenant
                or payload.get("vault") != self.vault_key
                or payload.get("embedder") != fingerprint
                or memory_id in seen
                or (
                    self.fingerprint_enabled
                    and (
                        payload.get("kind") != "memory"
                        or payload.get("ref") != f"mem:{memory_id}"
                        or not isinstance(payload.get("sha"), str)
                        or not payload.get("sha")
                    )
                )
            ):
                continue  # never trust the service with isolation
            if not isinstance(score, (int, float)) or not math.isfinite(score):
                continue
            if catalog is not None:
                try:
                    obj = catalog.contract.ObjectRecord(
                        ref=f"mem:{memory_id}",
                        kind="memory",
                        tenant=tenant,
                        privacy="none",
                        tombstone=catalog.tombstones.get(f"mem:{memory_id}"),
                    )
                    verdict = catalog.contract.admit(obj, catalog.profile)
                except (TypeError, ValueError, UnicodeError, OverflowError):
                    continue
                if not verdict.kept:
                    continue
            seen.add(memory_id)
            out.append(
                Candidate(
                    ref=memory_id,
                    ref_kind="memory_id",
                    score=round(float(score), 6),
                    provider=self.name,
                    rank=len(out) + 1,
                    extra={"why": "semantic"},
                )
            )
            if len(out) >= cap:
                break
        return out


def factory(
    settings: Mapping[str, Any] | None = None, *, vault_config: AdapterVaultConfig | None = None,
) -> QdrantProvider:
    """``module:factory`` entry: ``memfw_adapter_qdrant:factory``.

    The runtime passes ``embedder``; without one (``None`` or absent) the
    ``MEMFW_EMBEDDING_*`` environment builds the same endpoint's client, with
    ``embedding_timeout_seconds`` / ``embedding_batch_size`` when given. An
    injected embedder is used as given (never modified).
    """

    values = dict(settings or {})
    embedder = values.get("embedder")
    checked = Settings.from_mapping(values, vault_config=vault_config)
    tombstones = _factory_tombstones(values)
    if embedder is None:
        raw_version = values.get("embedder_version")
        embedder = embedder_from_env(
            timeout=checked.embedding_timeout_seconds,
            batch_size=checked.embedding_batch_size,
            model_version=None if raw_version is None else checked.embedder_version,
        )
    return QdrantProvider(
        checked,
        embedder=embedder,
        tombstones=tombstones,
        recall_vault_config=vault_config,
    )


factory.__dict__["accepts_vault_config"] = True


SPEC = AdapterSpec(
    name=NAME,
    kind="recall",
    factory=factory,
    requires=(),
    version=SERVER_VERSION,
    source="https://github.com/qdrant/qdrant",
    license="Apache-2.0",
)


__all__ = [
    "DEFAULT_CLEARANCE",
    "DEFAULT_COLLECTION",
    "DEFAULT_URL",
    "NAME",
    "PROJECTION_SEARCH_PAYLOAD",
    "SEARCH_PAYLOAD",
    "SERVER_SERIES",
    "SERVER_VERSION",
    "SPEC",
    "QdrantProvider",
    "Settings",
    "__version__",
    "factory",
    "kind_filter",
    "server_supported",
    "tenant_filter",
]

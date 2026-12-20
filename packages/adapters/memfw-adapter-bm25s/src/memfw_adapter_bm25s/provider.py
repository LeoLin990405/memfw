"""``Bm25sProvider``: BM25 recall over a vault's memories with bm25s, in process.

A ``RecallProvider`` (``memfw.ports``) next to the built-in FTS: lexical,
``memory_id`` refs, scores and ``why: lexical`` only, never text. It reads the
vault's memory files with the fail-closed reference reader and keeps its
index outside the vault (``store``), so a search never writes the vault.

Filtering follows the built-in ``FtsProvider``: the tenant is the one in the
Markdown, matched exactly (the empty tenant matches only itself), and applied
before the page is cut; a file that cannot be read is left out; ``as_of``,
lifecycle and validity are the coordinator's policy, as for FTS (whose
``compat_fts`` policy this provider passes too). Privacy is stricter than
FTS: only memories the ``clearance`` setting admits are indexed at all
(default ``public,shared``), because the index lives outside the vault.

Settings (``vault.yaml`` ``runtime.recall.adapters[].options``; the runtime
adds ``vault``):

``vault``
    The vault root (required).
``data_dir``
    Where the index lives (default ``~/.local/share/memfw/adapters/bm25s``);
    a directory at or under the vault root is refused.
``clearance``
    Comma separated privacy levels to index (default ``public,shared``).
``include_change_events``
    Whether to index operational change-event documents (default ``false``).
``name``, ``k1``, ``b``
    Provider name (default ``bm25s``) and the BM25 parameters (1.5, 0.75).

Unknown settings are refused, so a typo never silently runs with defaults.
"""

from __future__ import annotations

import importlib.util
import math
import os
import threading
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from . import store
from ._ports import (
    AdapterSpec,
    AdapterVaultConfig,
    Availability,
    Candidate,
    ProviderUnavailable,
    RecallBudget,
    VaultConfigReadError,
    check_name,
    inspect_generation,
    parse_clearance,
)

__version__ = "0.1.3"
#: The bm25s release this adapter is pinned to and tested with.
BM25S_VERSION: Final = "0.3.16"
NAME: Final = "bm25s"
#: Longest query accepted, in characters (as ``search_vault``).
MAX_QUERY_CHARS: Final = 512
DEFAULT_CLEARANCE: Final = "public,shared"
#: Settings the runtime fills in itself; ``embedder`` is accepted and ignored.
INJECTED: Final = frozenset({"vault", "embedder"})
KNOWN: Final = frozenset(
    {
        "vault",
        "embedder",
        "data_dir",
        "clearance",
        "name",
        "k1",
        "b",
        "include_change_events",
        "include_cards",
        "include_wiki",
        "mmap",
        "delta_threshold",
    }
)
_LEVELS: Final = frozenset({"public", "shared", "local-private"})


@dataclass(frozen=True, slots=True)
class Settings:
    """Checked settings (see the module docstring)."""

    vault: Path
    data_dir: Path | None = None
    clearance: frozenset[str] = frozenset({"public", "shared"})
    name: str = NAME
    k1: float = 1.5
    b: float = 0.75
    include_change_events: bool = False
    include_cards: bool = False
    include_wiki: bool = False
    mmap: bool = True
    delta_threshold: int = 128

    def __post_init__(self) -> None:
        for name in ("include_change_events", "include_cards", "include_wiki", "mmap"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be true or false")
        if type(self.delta_threshold) is not int or self.delta_threshold < 1:
            raise ValueError("delta_threshold must be a positive integer")

    @classmethod
    def from_mapping(cls, settings: Mapping[str, Any]) -> Settings:
        unknown = sorted(set(settings) - KNOWN)
        if unknown:
            raise ValueError("unknown bm25s settings: " + ", ".join(unknown))
        vault = settings.get("vault")
        if not isinstance(vault, (str, Path)) or not str(vault).strip():
            raise ValueError("bm25s needs a vault path")
        data_dir = settings.get("data_dir")
        if data_dir is not None and (not isinstance(data_dir, (str, Path)) or not str(data_dir)):
            raise ValueError("data_dir must be a path")
        raw = settings.get("clearance", DEFAULT_CLEARANCE)
        if not isinstance(raw, str):
            raise ValueError("clearance must be a comma separated string")
        tokens = {token.strip().lower() for token in raw.split(",") if token.strip()}
        if not tokens or not tokens <= _LEVELS:
            raise ValueError("clearance must name public, shared or local-private")
        clearance = parse_clearance(raw)
        if clearance is None:  # unreachable: tokens is not empty
            raise ValueError("clearance must name at least one level")
        name = settings.get("name", NAME)
        if not isinstance(name, str):
            raise ValueError("name must be a string")
        k1, b = settings.get("k1", 1.5), settings.get("b", 0.75)
        for label, value in (("k1", k1), ("b", b)):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{label} must be a number")
            if not math.isfinite(value) or value < 0:
                raise ValueError(f"{label} must be finite and not negative")
        if b > 1:
            raise ValueError("b must be at most 1")
        return cls(
            vault=Path(vault).expanduser(),
            data_dir=Path(data_dir).expanduser() if data_dir is not None else None,
            clearance=clearance,
            name=check_name(name, what="provider"),
            k1=float(k1),
            b=float(b),
            include_change_events=settings.get("include_change_events", False),
            include_cards=settings.get("include_cards", False),
            include_wiki=settings.get("include_wiki", False),
            mmap=settings.get("mmap", True),
            delta_threshold=settings.get("delta_threshold", 128),
        )


def _inside(path: Path, vault: Path) -> bool:
    """Whether ``path`` is the vault or below it, by name and by file identity.

    The resolved names catch symlinks; comparing each existing ancestor with
    the vault by device and inode (``os.path.samefile``) also catches a path
    that names the vault in another case on a case-insensitive file system
    (``<parent>/VAULT/idx``), where the names differ but the directory is the same.
    """

    resolved, root = path.resolve(), vault.resolve()
    if resolved == root or root in resolved.parents:
        return True
    if not root.exists():
        return False
    for ancestor in (resolved, *resolved.parents):
        try:
            if ancestor.exists() and os.path.samefile(ancestor, root):
                return True
        except OSError:
            continue
    return False


def _missing_dependency() -> str | None:
    for module in ("bm25s", "numpy", "jieba"):
        if importlib.util.find_spec(module) is None:
            return module
    return None


class Bm25sProvider:
    """Lexical recall with bm25s over the memories the clearance admits."""

    lexical = True

    def __init__(
        self, settings: Settings, *, vault_config: AdapterVaultConfig | None = None,
    ) -> None:
        self.settings = settings
        self.name = settings.name
        # A later symlink change must not move the corpus or the index.
        try:
            self.root = settings.vault.expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            raise VaultConfigReadError("config_unreadable") from None
        self._vault_config = vault_config
        self.projection_version = ""
        self._lock = threading.Lock()
        self._built: store.Built | None = None
        # Resolved once, here: a relative data_dir (or HOME) changing later must
        # not move the index, and the vault check below must hold for the path
        # that is actually used.
        base = settings.data_dir or store.default_data_dir()
        self._base = base.expanduser().resolve()
        if _inside(self._base / store.vault_key(self.root), self.root):
            raise ValueError("data_dir must be outside the vault")

    # --- the index ------------------------------------------------------------

    def index_dir(self) -> Path:
        """``<data_dir>/<vault key>``, absolute (resolved when the provider was built)."""

        return self._base / store.vault_key(self.root)

    def _fingerprint(self, vault_config: AdapterVaultConfig) -> str:
        settings = self.settings
        values = [
            BM25S_VERSION,
            repr(settings.k1),
            repr(settings.b),
            ",".join(sorted(settings.clearance)),
        ]
        if settings.include_cards:
            values.append("include-cards")
        if settings.include_wiki:
            values.append("include-wiki")
        if settings.delta_threshold != 128:
            values.append(f"threshold={settings.delta_threshold}")
        if settings.include_change_events:
            # Only the opt-in adds a value, so the default fingerprint is unchanged.
            values.append("include-change-events")
        if os.environ.get("MEMFW_CATALOG_ADMIT_BM25S") == "1":
            values.append("catalog-admission-v1")
            if os.environ.get("MEMFW_CATALOG_DB"):
                # Read before either cache fast-path: an unavailable catalog must
                # fail closed, and a new snapshot must select another disk build.
                values.append(store.catalog_tombstones_sha256())
        return store.fingerprint(self.root, settings=values, vault_config=vault_config)

    def refresh(self) -> store.Built:
        """The current build: the loaded one, the saved one, or a new one (saved).

        A request uses its accepted config for both admission and fingerprinting.
        A new build is only published while that generation is still current.

        Legacy admission keeps the original race behavior: a changed build is
        returned for this call but not saved. Catalog admission discards that
        build and retries once; if the input keeps changing, it returns no
        candidates without saving, and the next call reads it again.
        """

        with self._lock:
            config = self._vault_config
            if config is None:
                config = store.read_vault_config(self.root)
            generation = config.generation

            def config_is_current() -> bool:
                return inspect_generation(self.root) == (generation, "")

            before = self._fingerprint(config)
            built = self._built
            if built is not None and built.fingerprint == before:
                return built
            directory = self.index_dir()
            settings = self.settings
            try:
                built = store.load(directory, before, mmap=settings.mmap)
            except store.ModelIntegrityError:
                # Corrupted cached generation must never crash search/status;
                # fall through to store.update() + store.save(), which skips
                # the damaged directory as a base and quarantines it before
                # atomically publishing a fresh generation.
                built = None
            if built is None:
                catalog_admission = os.environ.get("MEMFW_CATALOG_ADMIT_BM25S") == "1"
                for attempt in range(2 if catalog_admission else 1):
                    built = store.update(
                        self.root, directory, settings, config, before, BM25S_VERSION
                    )
                    after = self._fingerprint(config)
                    if after == before:
                        saved = store.save(
                            built, directory, bm25s_version=BM25S_VERSION,
                            can_publish=config_is_current,
                        )
                        if saved is None:
                            built.fingerprint = ""
                        break
                    built.fingerprint = ""
                    if not catalog_admission:
                        break
                    if attempt == 0:
                        before = after
                    else:
                        # A still-changing input has no coherent safe candidate set.
                        built = store.Built("", None, (), (), {})
                assert built is not None
            self._built = built
            self.projection_version = f"bm25s-{built.fingerprint[:16]}" if built.fingerprint else ""
            return built

    def status(self) -> dict[str, Any]:
        """Counts only (documents, skipped), never ids or text."""

        built = self.refresh()
        return {
            "provider": self.name,
            "documents": len(built.ids),
            "memory_documents": built.memory_documents,
            "change_event_documents": built.change_event_documents,
            "vault_documents_considered": built.vault_documents_considered,
            "skipped": dict(built.skipped),
            "fingerprint": built.fingerprint,
            "index_dir": str(self.index_dir()),
        }

    # --- RecallProvider -------------------------------------------------------

    def available(self) -> Availability:
        if self._vault_config is None:
            generation, error = inspect_generation(self.root)
            if error:
                return Availability.missing("config_error")
        else:
            generation = self._vault_config.generation
        if generation is None:
            return Availability.missing("no_vault")
        missing = _missing_dependency()
        if missing is not None:
            return Availability.missing("missing_dependency")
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
        """At most ``limit`` (and ``budget.max_candidates``) ids of ``tenant``, best first.

        ``as_of`` is not applied here; the coordinator's policy enforces it.
        Ties break on the memory id, so a repeated call gives the same order.
        """

        del as_of
        if not isinstance(query, str) or len(query) > MAX_QUERY_CHARS:
            raise ValueError("query must be a string of at most 512 characters")
        cap = min(int(limit), budget.max_candidates)
        if cap < 1 or not query.strip():
            return []
        try:
            built = self.refresh()
        except VaultConfigReadError as exc:
            raise ProviderUnavailable("config_error", code="config_error") from exc
        terms = store.hashed(store.tokenize(query))
        ranked = sorted(built.score(terms, tenant), key=lambda item: (-item[0], item[1]))
        return [
            Candidate(
                ref=memory_id,
                ref_kind="path" if "/" in memory_id else "memory_id",
                score=round(score, 6),
                provider=self.name,
                rank=rank,
                extra={"why": "lexical"},
            )
            for rank, (score, memory_id) in enumerate(ranked[:cap], start=1)
        ]


def factory(
    settings: Mapping[str, Any] | None = None, *, vault_config: AdapterVaultConfig | None = None,
) -> Bm25sProvider:
    """``module:factory`` entry: ``memfw_adapter_bm25s:factory``."""

    return Bm25sProvider(Settings.from_mapping(settings or {}), vault_config=vault_config)


factory.__dict__["accepts_vault_config"] = True

SPEC = AdapterSpec(
    name=NAME,
    kind="recall",
    factory=factory,
    requires=("bm25s", "numpy", "jieba"),
    version=BM25S_VERSION,
    source="https://github.com/xhluca/bm25s",
    license="MIT",
)


__all__ = [
    "BM25S_VERSION",
    "DEFAULT_CLEARANCE",
    "MAX_QUERY_CHARS",
    "NAME",
    "SPEC",
    "Bm25sProvider",
    "Settings",
    "__version__",
    "factory",
]

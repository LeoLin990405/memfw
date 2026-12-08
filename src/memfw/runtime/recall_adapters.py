"""Operator-configured recall adapters for ``mode=two_stage`` (``runtime.recall.adapters``).

Off by default: without the key nothing is read beyond ``vault.yaml`` and the
two_stage providers are exactly FTS (plus hybrid with an embedder), as before.
With it, each entry names an adapter's ``module:factory`` and its options::

    runtime:
      recall:
        adapters:
          - factory: "memfw_adapter_bm25s:factory"
            options: {clearance: "public,shared"}
            weight: 1.0            # RRF weight (default 1.0)
            timeout_seconds: 3.0   # per-provider wait (default: the runtime's)

The factory is called with one mapping: the entry's ``options`` plus two keys
the runtime fills in, ``vault`` (the vault root, a string) and ``embedder``
(the runtime's embedding provider, the ``MEMFW_EMBEDDING_*`` one, or
``None``). ``options`` may not set them. It must return a ``RecallProvider``
whose name is not taken. A factory should be cheap (check settings, build
objects): it runs on the first ``two_stage`` call, possibly more than once
when calls race, and network or heavy I/O belongs in ``available()`` and
``search()``, which the coordinator bounds by the provider's budget. The
kernel never imports an adapter by name: the module comes only from this
operator setting, never from a request. A factory that sets
``accepts_vault_config = True`` also receives the accepted generation and
adapter-facing vault settings by keyword.

Fails closed: a malformed section or an adapter that cannot be loaded raises
``RecallAdapterError`` (a ``ValueError`` with a fixed ``code``), so
``two_stage`` errors instead of silently running without it. An adapter that
loads but cannot serve (its service is down) is the coordinator's business:
it is reported as degraded and the other providers answer (T7).
"""

from __future__ import annotations

import importlib
import math
import os
import re
from collections.abc import Callable, Mapping, Sequence
from copy import deepcopy
from dataclasses import dataclass, field
from importlib.metadata import entry_points
from pathlib import Path
from typing import Any, Final

from memfw.note_keywords import NoteKeywordProvider
from memfw.ports.protocols import RecallProvider
from memfw.ports.types import Availability, ProviderUnavailable, check_name
from memfw.ports.vault_yaml_io import AdapterVaultConfig

#: The keys the runtime fills in; ``options`` may not set them.
INJECTED_KEYS: Final = ("vault", "embedder")
#: At most this many adapters (each holds a worker thread while it runs).
MAX_ADAPTERS: Final = 8
#: Longest accepted ``timeout_seconds``.
MAX_TIMEOUT_SECONDS: Final = 30.0
_SPEC = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*$")
_ENTRY_KEYS: Final = frozenset({"factory", "options", "weight", "timeout_seconds"})


class RecallAdapterError(ValueError):
    """A recall adapter setting that cannot be used; ``code`` is a fixed reason."""

    def __init__(self, code: str, *, message: str | None = None) -> None:
        super().__init__(message if message is not None else f"recall adapter: {code}")
        self.code = code


class RecallConfigError(RecallAdapterError):
    """An operator setting rejected before recall, with a fixed internal diagnostic."""

    public_code: Final = "config_error"

    def __init__(
        self, code: str, *, diagnostic: str | None = None, message: str | None = None,
    ) -> None:
        super().__init__(code, message=message)
        self.diagnostic = code if diagnostic is None else diagnostic


#: Adapter codes raised while reading an entry, before the provider runs.
#: CLI, native MCP, and Fleet map this set to ``config_error``. A later
#: diagnostic, including ``bad_fts_term_fallback``, keeps its own message.
PUBLIC_LOAD_CODES: Final = frozenset({
    "bad_config",
    "bad_entry",
    "bad_factory",
    "reserved_option",
    "not_importable",
    "factory_error",
    "not_a_provider",
    "duplicate_name",
})


def public_config_token(exc: RecallAdapterError) -> str | None:
    """The public token for a load-time adapter error, or ``None`` to keep ``str(exc)``."""

    if isinstance(exc, RecallConfigError) or exc.code in PUBLIC_LOAD_CODES:
        return RecallConfigError.public_code
    return None


@dataclass(frozen=True, slots=True)
class AdapterEntry:
    """One checked ``runtime.recall.adapters`` entry."""

    factory: str
    options: Mapping[str, Any] = field(default_factory=dict)
    weight: float = 1.0
    timeout_seconds: float | None = None


@dataclass(frozen=True, slots=True)
class LoadedAdapter:
    """A built provider and the coordinator settings its entry asked for."""

    provider: RecallProvider
    weight: float
    timeout_seconds: float | None


def _number(value: Any, code: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise RecallConfigError(code)
    try:
        number = float(value)
    except OverflowError:
        raise RecallConfigError(code) from None
    if not math.isfinite(number):
        raise RecallConfigError(code)
    return number


def parse_entries(config: Mapping[str, Any]) -> tuple[AdapterEntry, ...]:
    """The checked entries of a parsed ``vault.yaml``; none without the key."""

    section = config.get("runtime")
    if section is None:
        return ()
    if not isinstance(section, Mapping):
        raise RecallAdapterError("bad_config")
    recall = section.get("recall")
    if recall is None:
        return ()
    if not isinstance(recall, Mapping):
        raise RecallAdapterError("bad_config")
    raw = recall.get("adapters")
    if raw is None:
        return ()
    if not isinstance(raw, list) or len(raw) > MAX_ADAPTERS:
        raise RecallAdapterError("bad_config")
    entries: list[AdapterEntry] = []
    for item in raw:
        if not isinstance(item, Mapping) or not set(item) <= _ENTRY_KEYS:
            raise RecallAdapterError("bad_entry")
        spec = item.get("factory")
        if not isinstance(spec, str) or not _SPEC.fullmatch(spec):
            raise RecallAdapterError("bad_factory")
        options = item.get("options", {})
        if not isinstance(options, Mapping) or not all(isinstance(k, str) for k in options):
            raise RecallConfigError("bad_options")
        if any(key in options for key in INJECTED_KEYS):
            raise RecallAdapterError("reserved_option")
        weight = _number(item.get("weight", 1.0), "bad_weight")
        if weight < 0:
            raise RecallConfigError("bad_weight")
        raw_timeout = item.get("timeout_seconds")
        timeout: float | None = None
        if raw_timeout is not None:
            if (
                isinstance(raw_timeout, bool)
                or not isinstance(raw_timeout, (int, float))
                or not 0 < raw_timeout <= MAX_TIMEOUT_SECONDS
            ):
                raise RecallConfigError("bad_timeout")
            timeout = float(raw_timeout)
        entries.append(AdapterEntry(spec, dict(options), weight, timeout))
    return tuple(entries)


def import_factory(spec: str) -> Callable[..., Any]:
    """Validate and import an operator-configured ``module:callable`` factory."""

    if not isinstance(spec, str) or not _SPEC.fullmatch(spec):
        raise RecallAdapterError("bad_factory")
    module_name, _, attribute = spec.partition(":")
    try:
        factory = getattr(importlib.import_module(module_name), attribute)
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception:  # noqa: BLE001 - import text and tracebacks stay off public exits
        raise RecallAdapterError("not_importable") from None
    if not callable(factory):
        raise RecallAdapterError("not_importable")
    result: Callable[..., Any] = factory
    return result


def load_adapters(
    entries: Sequence[AdapterEntry],
    *,
    root: Path,
    embedder: Any,
    taken: Sequence[str] = (),
    vault_config: AdapterVaultConfig | None = None,
    diagnostic: bool = False,
) -> tuple[LoadedAdapter, ...]:
    """Import and build each entry's provider; ``taken`` are names already in use."""

    names = set(taken)
    loaded: list[LoadedAdapter] = []
    for entry in entries:
        try:
            factory = import_factory(entry.factory)
        except (RecallAdapterError, KeyboardInterrupt):
            raise
        except BaseException:
            # The status probe: a module that exits while importing is a
            # configuration fault, never the end of the diagnostic thread.
            if not diagnostic:
                raise
            raise RecallAdapterError("not_importable") from None
        try:
            # Factories may normalize nested values that YAML shares with other sections.
            settings = {**deepcopy(entry.options), "vault": str(root), "embedder": embedder}
            if vault_config is not None and getattr(factory, "accepts_vault_config", False) is True:
                provider = factory(settings, vault_config=vault_config)
            else:
                provider = factory(settings)
        except Exception:  # noqa: BLE001 - an adapter's message never reaches the caller
            raise RecallAdapterError("factory_error") from None
        except KeyboardInterrupt:
            raise
        except BaseException:
            # SystemExit and the like from a factory (``memfw.cli:app``): the
            # status probe reports it as ``factory_error``; two_stage keeps
            # its v0.8.0 behaviour.
            if not diagnostic:
                raise
            raise RecallAdapterError("factory_error") from None
        try:
            provider_ok = isinstance(provider, RecallProvider)
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception:  # noqa: BLE001 - provider text stays off the public exit
            raise RecallAdapterError("not_a_provider") from None
        if not provider_ok:
            raise RecallAdapterError("not_a_provider")
        try:
            name = getattr(provider, "name", None)
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception:  # noqa: BLE001 - provider text stays off the public exit
            raise RecallAdapterError("not_a_provider") from None
        if not isinstance(name, str) or name in names:
            raise RecallAdapterError("duplicate_name")
        names.add(name)
        if name == "qmd-notes" and not diagnostic:
            provider = NoteKeywordProvider(provider)
        loaded.append(LoadedAdapter(provider, entry.weight, entry.timeout_seconds))
    return tuple(loaded)


# Bundled adapter distributions whose factory or lookup can write. The core
# wheel has no static adapter imports: a probe never imports these packages
# and classifies an entry by the top-level package of its ``module:factory``
# spec, so ``memfw_adapter_bm25s.provider:factory`` is the same package as
# ``memfw_adapter_bm25s:factory``.
_PROBE_REGISTRATIONS = {
    "pageindex": ("memfw-adapter-pageindex", "factory"),
    "qdrant": ("memfw-adapter-qdrant", "factory"),
    "qmd": ("memfw-adapter-qmd", "memory_factory"),
    "qmd-notes": ("memfw-adapter-qmd", "notes_factory"),
    "bm25s": ("memfw-adapter-bm25s", "factory"),
}
#: Top-level module of each bundled distribution -> its package category.
_PROBE_PACKAGES: Final = {
    distribution.replace("-", "_"): name.partition("-")[0]
    for name, (distribution, _attribute) in _PROBE_REGISTRATIONS.items()
}
#: Provider names fixed by the bundled factories (the others read ``options.name``).
_FIXED_PROVIDER_NAMES: Final = {
    ("qmd", attribute): name
    for name, (distribution, attribute) in _PROBE_REGISTRATIONS.items()
    if distribution == "memfw-adapter-qmd"
}


def _probe_package(spec: str) -> str | None:
    """The bundled package category of ``spec`` by its top-level module, if any.

    Compared case-insensitively: with ``PYTHONCASEOK`` on a case-insensitive
    file system, ``MEMFW_ADAPTER_BM25S:factory`` imports the bundled package.
    """

    return _PROBE_PACKAGES.get(spec.partition(":")[0].split(".")[0].lower())


def _verified_probe_packages() -> frozenset[str]:
    """Bundled package categories whose installed registrations are intact.

    Any doubt -- unreadable metadata, a registration that cannot be read or
    does not belong to its bundled distribution -- leaves the package out, and
    an unverified bundled package is held back whole (fail closed).
    """

    try:
        points = list(entry_points(group="memfw.adapters"))
    except Exception:
        return frozenset()

    verified: set[str] = set()
    broken: set[str] = set()
    for point in points:
        try:
            name = point.name
        except Exception:
            continue
        registration = _PROBE_REGISTRATIONS.get(name)
        if registration is None:
            continue
        distribution, _attribute = registration
        category = _PROBE_PACKAGES[distribution.replace("-", "_")]
        try:
            ok = (
                point.dist is not None
                and point.dist.name == distribution
                and point.module == distribution.replace("-", "_")
            )
        except Exception:
            ok = False
        (verified if ok else broken).add(category)
    return frozenset(verified - broken)


def _held_provider_name(category: str, entry: AdapterEntry) -> str:
    """The provider name ``two_stage`` would give a held entry, checked without importing."""

    attribute = entry.factory.partition(":")[2]
    fixed = _FIXED_PROVIDER_NAMES.get((category, attribute))
    if fixed is not None:
        return fixed
    if category == "qmd":
        return "qmd"
    name = entry.options.get("name", category) if category in {"bm25s", "qdrant"} else category
    try:
        return check_name(name, what="provider")
    except ValueError:
        # The bundled factory rejects the same value when two_stage builds it.
        raise RecallAdapterError("factory_error") from None


@dataclass(slots=True)
class _UnavailableAdapter:
    name: str

    def available(self) -> Availability:
        return Availability.missing("diagnostic_source_unavailable")

    def search(self, *_args: Any, **_kwargs: Any) -> Any:
        raise ProviderUnavailable("diagnostic_source_unavailable")


def load_diagnostic_adapters(
    entries: Sequence[AdapterEntry],
    *,
    root: Path,
    embedder: Any,
    taken: Sequence[str],
    vault_config: AdapterVaultConfig | None = None,
) -> tuple[LoadedAdapter, ...]:
    """Load entries as ``two_stage`` does, holding back packages with write paths.

    Each entry goes through :func:`load_adapters`, the loader ``two_stage``
    uses, so an operator ``module:factory`` is imported and built the same way
    and a load-time failure (``not_importable``, ``factory_error`` and the
    rest of :data:`PUBLIC_LOAD_CODES`) raises instead of being disguised as an
    unavailable source. An entry whose spec names a bundled adapter package
    (by its top-level module, whatever the submodule or attribute) is never
    imported when that package can write: BM25S always (it builds a
    projection); catalog-enabled QMD and Qdrant (they can open a SQLite
    database without the diagnostic WAL guard); PageIndex outside
    ``mode: titles``; and every bundled package whose installed registration
    cannot be verified. A held entry first gets the checks ``two_stage`` can
    make without importing it -- its provider name must be valid and unique
    (``factory_error`` / ``duplicate_name``) -- and is then replaced by an
    unavailable placeholder under that name.
    """

    if not entries:
        return ()
    names = set(taken)
    result: list[LoadedAdapter] = []
    verified = _verified_probe_packages()
    blocked = {"bm25s"}
    if os.environ.get("MEMFW_CATALOG_DB"):
        if os.environ.get("MEMFW_CATALOG_ADMIT_QMD") == "1":
            blocked.add("qmd")
        if any(os.environ.get(key) == "1" for key in (
            "MEMFW_CATALOG_ADMIT_QDRANT", "MEMFW_CATALOG_EMBEDDER_QDRANT",
        )):
            blocked.add("qdrant")
    for entry in entries:
        category = _probe_package(entry.factory)
        held = category is not None and (
            category not in verified
            or category in blocked
            or (category == "pageindex" and entry.options.get("mode") != "titles")
        )
        if category is None or not held:
            (loaded,) = load_adapters(
                [entry],
                root=root,
                embedder=embedder,
                taken=tuple(names),
                vault_config=vault_config,
                diagnostic=True,
            )
        else:
            name = _held_provider_name(category, entry)
            if name in names:
                raise RecallAdapterError("duplicate_name")
            loaded = LoadedAdapter(_UnavailableAdapter(name), entry.weight, entry.timeout_seconds)
        names.add(loaded.provider.name)
        result.append(loaded)
    return tuple(result)


__all__ = [
    "INJECTED_KEYS",
    "MAX_ADAPTERS",
    "AdapterEntry",
    "LoadedAdapter",
    "RecallAdapterError",
    "import_factory",
    "load_adapters",
    "parse_entries",
]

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
import threading
from collections.abc import Callable, Collection, Mapping, Sequence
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
_ENTRY_KEYS: Final = frozenset(
    {"factory", "options", "weight", "timeout_seconds", "timeout_s", "source"}
)
_RESERVED_FALLBACK_NAMES: Final = frozenset(
    {"fts", "hybrid", "memory", "notes", "conversations", "events"}
)
#: ``adapter_<n>`` is the index identity namespace; a configured ``source`` never claims it.
_INDEX_NAME = re.compile(r"^adapter_[0-9]+$")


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
    source: str | None = None


@dataclass(frozen=True, slots=True)
class LoadedAdapter:
    """A built provider and the coordinator settings its entry asked for."""

    provider: RecallProvider
    weight: float
    timeout_seconds: float | None
    index: int = 0
    source: str | None = None
    declared_source: str | None = None


@dataclass(frozen=True, slots=True)
class FailedAdapter:
    """A recall adapter entry that failed to load without aborting sibling sources."""

    name: str
    code: str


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


def _configured_source(value: Any) -> str | None:
    """Explicit ``source`` identity. A missing or invalid value is not a name."""

    if not isinstance(value, str):
        return None
    stripped = value.strip()
    if not stripped:
        return None
    try:
        return check_name(stripped, what="source")
    except ValueError:
        return None


def _raw_failure_name(item: Any, idx: int) -> str:
    """Degraded key for an entry that never became an ``AdapterEntry``."""

    if isinstance(item, Mapping):
        name = _configured_source(item.get("source"))
        if (
            name is not None
            and name not in _RESERVED_FALLBACK_NAMES
            and name != "manual"
            and not _INDEX_NAME.fullmatch(name)
        ):
            return name
    return f"adapter_{idx}"


def _declared_source_name(module: Any) -> str | None:
    """``SPEC.source_name`` is the adapter's public source id. Config cannot rename it."""

    spec_obj = getattr(module, "SPEC", None)
    raw = getattr(spec_obj, "source_name", None)
    if not isinstance(raw, str):
        return None
    try:
        checked = check_name(raw, what="source_name")
    except ValueError:
        return None
    if checked in _RESERVED_FALLBACK_NAMES:
        return None
    return checked


def _isolated_failure_name(
    entry: AdapterEntry,
    orig_idx: int,
    names: Collection[str],
    module: Any | None = None,
) -> str:
    """Degraded key for one failed load.

    A module that imported uses ``SPEC.source_name`` when that name is declared
    and still free. Otherwise the key is ``adapter_<index>``. A configured
    ``source``, ``SPEC.name``, and ``options.label`` are not an identity.
    A module that never imported keeps a non-reserved configured ``source``
    (the ``source: notebooks`` missing-module case) and otherwise the index.
    A configured ``adapter_<n>`` is never a key: that namespace belongs to the
    entry at index ``n``.
    """

    if module is not None:
        declared = _declared_source_name(module)
        if declared and declared not in names:
            return declared
        return f"adapter_{orig_idx}"
    configured = entry.source
    if (
        isinstance(configured, str)
        and configured
        and configured not in names
        and configured not in _RESERVED_FALLBACK_NAMES
        and configured != "manual"
        and not _INDEX_NAME.fullmatch(configured)
    ):
        return configured
    return f"adapter_{orig_idx}"


def _spec_name_or_fallback(module: Any, idx: int, *, taken: Collection[str] = ()) -> str:
    spec_obj = getattr(module, "SPEC", None)
    raw = getattr(spec_obj, "name", None)
    if isinstance(raw, str):
        try:
            checked = check_name(raw, what="name")
        except ValueError:
            pass
        else:
            if checked not in _RESERVED_FALLBACK_NAMES and checked not in taken:
                return checked
    return f"adapter_{idx}"


def _parse_one_entry(item: Any) -> AdapterEntry:
    if not isinstance(item, Mapping) or not set(item) <= _ENTRY_KEYS:
        raise RecallAdapterError("bad_entry")
    spec = item.get("factory")
    if not isinstance(spec, str) or not _SPEC.fullmatch(spec):
        raise RecallAdapterError("bad_factory")
    options = item.get("options", {})
    # A missing key defaults to {}. Explicit null is bad_options, same as step 14.
    if not isinstance(options, Mapping) or not all(isinstance(k, str) for k in options):
        raise RecallConfigError("bad_options")
    if any(key in options for key in INJECTED_KEYS):
        raise RecallAdapterError("reserved_option")
    source: str | None = None
    if "source" in item:
        source = _configured_source(item.get("source"))
        if source is None or source in _RESERVED_FALLBACK_NAMES:
            raise RecallAdapterError("bad_entry")
    weight = _number(item.get("weight", 1.0), "bad_weight")
    if weight < 0:
        raise RecallConfigError("bad_weight")
    raw_timeout_seconds = item.get("timeout_seconds")
    raw_timeout_s = item.get("timeout_s")
    if raw_timeout_seconds is not None and raw_timeout_s is not None:
        raise RecallConfigError("bad_timeout")
    raw_timeout = raw_timeout_seconds if raw_timeout_seconds is not None else raw_timeout_s
    timeout: float | None = None
    if raw_timeout is not None:
        timeout = _number(raw_timeout, "bad_timeout")
        if not 0 < timeout <= MAX_TIMEOUT_SECONDS:
            raise RecallConfigError("bad_timeout")
    return AdapterEntry(spec, dict(options), weight, timeout, source)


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
    return tuple(_parse_one_entry(item) for item in raw)


def parse_entries_isolated(
    config: Mapping[str, Any],
) -> tuple[tuple[tuple[int, AdapterEntry], ...], tuple[FailedAdapter, ...]]:
    """Parse ``runtime.recall.adapters`` isolating per-entry failures from siblings."""

    section = config.get("runtime")
    if section is None:
        return (), ()
    if not isinstance(section, Mapping):
        return (), (FailedAdapter(name="adapter_0", code="bad_config"),)
    recall = section.get("recall")
    if recall is None:
        return (), ()
    if not isinstance(recall, Mapping):
        return (), (FailedAdapter(name="adapter_0", code="bad_config"),)
    raw = recall.get("adapters")
    if raw is None:
        return (), ()
    if not isinstance(raw, list) or len(raw) > MAX_ADAPTERS:
        return (), (FailedAdapter(name="adapter_0", code="bad_config"),)
    if not raw:
        return (), ()
    entries: list[tuple[int, AdapterEntry]] = []
    failed: list[FailedAdapter] = []
    for idx, item in enumerate(raw):
        try:
            entries.append((idx, _parse_one_entry(item)))
        except RecallAdapterError as exc:
            failed.append(FailedAdapter(name=_raw_failure_name(item, idx), code=exc.code))
    return tuple(entries), tuple(failed)


def _import_adapter_module(module_name: str) -> Any:
    return importlib.import_module(module_name)


def import_factory(spec: str) -> Callable[..., Any]:
    """Validate and import an operator-configured ``module:callable`` factory."""

    if not isinstance(spec, str) or not _SPEC.fullmatch(spec):
        raise RecallAdapterError("bad_factory")
    module_name, _, attribute = spec.partition(":")
    try:
        factory = getattr(_import_adapter_module(module_name), attribute)
    except (KeyboardInterrupt, SystemExit):
        raise
    except Exception:  # noqa: BLE001 - import text and tracebacks stay off public exits
        raise RecallAdapterError("not_importable") from None
    if not callable(factory):
        raise RecallAdapterError("not_importable")
    result: Callable[..., Any] = factory
    return result


def _on_main_thread() -> bool:
    return threading.current_thread() is threading.main_thread()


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
        except RecallAdapterError:
            raise
        except KeyboardInterrupt:
            # Off the main thread it cannot be the operator's Ctrl-C; for the
            # status probe it is adapter code, like SystemExit (int082b M-5).
            if not diagnostic or _on_main_thread():
                raise
            raise RecallAdapterError("not_importable") from None
        except BaseException:
            # The status probe: a module that exits while importing is a
            # configuration fault, never the end of the diagnostic thread.
            if not diagnostic:
                raise
            raise RecallAdapterError("not_importable") from None
        # Factories may normalize nested values that YAML shares with other sections.
        settings = {**deepcopy(entry.options), "vault": str(root), "embedder": embedder}
        try:
            if vault_config is not None and getattr(factory, "accepts_vault_config", False) is True:
                provider = factory(settings, vault_config=vault_config)
            else:
                provider = factory(settings)
        except Exception:  # noqa: BLE001 - an adapter's message never reaches the caller
            raise RecallAdapterError("factory_error") from None
        except KeyboardInterrupt:
            if not diagnostic or _on_main_thread():
                raise
            raise RecallAdapterError("factory_error") from None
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


def load_adapters_isolated(
    entries: Sequence[AdapterEntry],
    *,
    root: Path,
    embedder: Any,
    taken: Sequence[str] = (),
    indices: Sequence[int] | None = None,
) -> tuple[tuple[LoadedAdapter, ...], tuple[FailedAdapter, ...]]:
    """Load each entry independently so one failed adapter never blocks sibling sources."""

    reserved = frozenset(taken)
    names = set(reserved)
    loaded: list[LoadedAdapter] = []
    failed: list[FailedAdapter] = []

    def _record_failure(failed_name: str, code: str) -> None:
        names.add(failed_name)
        failed.append(FailedAdapter(name=failed_name, code=code))

    for pos, entry in enumerate(entries):
        orig_idx = indices[pos] if indices is not None else pos
        if not isinstance(entry.factory, str) or not _SPEC.fullmatch(entry.factory):
            _record_failure(_isolated_failure_name(entry, orig_idx, names), "bad_factory")
            continue
        module_name, _, attribute = entry.factory.partition(":")
        try:
            module = _import_adapter_module(module_name)
        except RecallAdapterError as exc:
            _record_failure(_isolated_failure_name(entry, orig_idx, names), exc.code)
            continue
        except Exception:  # noqa: BLE001 - isolate bad/missing external modules
            _record_failure(_isolated_failure_name(entry, orig_idx, names), "not_importable")
            continue
        declared = _declared_source_name(module)
        if entry.source and declared and entry.source != declared:
            # A written source that disagrees with the declaration is an item
            # config error. Do not publish rows under the configured name.
            _record_failure(f"adapter_{orig_idx}", "config_error")
            continue
        known_name = _isolated_failure_name(entry, orig_idx, names, module)
        try:
            factory = getattr(module, attribute)
        except AttributeError:
            _record_failure(known_name, "not_importable")
            continue
        if not callable(factory):
            _record_failure(known_name, "not_importable")
            continue
        settings = {**entry.options, "vault": str(root), "embedder": embedder}
        try:
            provider = factory(settings)
        except RecallAdapterError as exc:
            _record_failure(known_name, exc.code)
            continue
        except Exception:  # noqa: BLE001 - an adapter's message never reaches the caller
            _record_failure(known_name, "factory_error")
            continue
        try:
            provider_ok = isinstance(provider, RecallProvider)
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception:  # noqa: BLE001 - provider text stays off the public exit
            _record_failure(known_name, "not_a_provider")
            continue
        if not provider_ok:
            _record_failure(known_name, "not_a_provider")
            continue
        try:
            name = getattr(provider, "name", None)
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception:  # noqa: BLE001 - provider text stays off the public exit
            _record_failure(known_name, "not_a_provider")
            continue
        try:
            pointer = callable(getattr(provider, "search_pointers", None))
        except (KeyboardInterrupt, SystemExit):
            raise
        except Exception:  # noqa: BLE001 - a hostile provider is not a pointer
            pointer = False
        # A pointer adapter's public identity is its declared name or its index.
        # Its self-reported name is not an identity, so it neither reserves a
        # name nor collides with one; only the built-in names stay off limits.
        # A memory adapter's provider name is its channel name, as in 0.8.1.
        identity = (declared or f"adapter_{orig_idx}") if pointer else name
        if (
            not isinstance(name, str)
            or (pointer and name in reserved)
            or identity in names
        ):
            _record_failure(
                _isolated_failure_name(entry, orig_idx, names, module),
                "duplicate_name",
            )
            continue
        names.add(str(identity))
        if name == "qmd-notes":
            provider = NoteKeywordProvider(provider)
        loaded.append(
            LoadedAdapter(
                provider,
                entry.weight,
                entry.timeout_seconds,
                index=orig_idx,
                source=entry.source,
                declared_source=declared,
            )
        )
    return tuple(loaded), tuple(failed)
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
    "FailedAdapter",
    "LoadedAdapter",
    "RecallAdapterError",
    "import_factory",
    "load_adapters",
    "load_adapters_isolated",
    "parse_entries",
    "parse_entries_isolated",
]

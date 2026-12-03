"""Operator-configured notes gateway loader for ``mcp.notes_gateway`` in ``vault.yaml``.

Off by default: when ``mcp.notes_gateway`` is absent (or ``fleet_compat`` is
disabled), nothing is imported or constructed and behaviour is byte-identical
to v0.8.0.

Configuration shape::

    mcp:
      fleet_compat: true
      notes_gateway:
        factory: "<module>:<callable>"
        options:
          clearance: "public,shared"
          legacy_privacy: "local-private"
        timeout_seconds: 5.0

Contract:
- ``factory(options: Mapping[str, Any]) -> gateway`` (single Mapping argument).
- When ``options`` omits ``clearance``, ``memfw-mcp`` injects a comma-separated
  clearance string (default ``"public,shared"``).
- Any invalid configuration, import error, or factory error is captured as a
  fail-closed ``NotesGatewayState(status="config_error")`` so the server still
  starts and never leaks configured option values or raw tracebacks.
"""

from __future__ import annotations

import os
import re
import stat
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Generic, Literal, TypeVar

import yaml

from memfw.ports.privacy import (
    LEGACY_PRIVACY_FALLBACK,
    PRIVACY_LEVELS,
    REMOTE_CLEARANCE,
)
from memfw.recall.coordinator import MAX_WAIT_SECONDS, InflightRegistry
from memfw.runtime.recall_adapters import import_factory

DEFAULT_NOTES_GATEWAY_TIMEOUT_SECONDS: Final[float] = 5.0
MAX_NOTES_GATEWAY_TIMEOUT_SECONDS: Final[float] = 300.0
DEFAULT_NOTES_GATEWAY_MAX_INFLIGHT: Final[int] = 8

_MAX_VAULT_YAML_BYTES: Final[int] = 256 * 1024
_FACTORY_SPEC_RE: Final = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*:[A-Za-z_][A-Za-z0-9_]*$"
)
_ENTRY_KEYS: Final = frozenset({"factory", "options", "timeout_seconds"})
_CANONICAL_CLEARANCE_ORDER: Final = ("public", "shared", "local-private")
_COMPAT_CLEARANCE_TOKENS: Final = frozenset({"public", "shared", "fleet", "local-private"})

T = TypeVar("T")


class _UniqueSafeLoader(yaml.SafeLoader):
    """YAML safe loader rejecting duplicate mapping keys."""


def _construct_unique_mapping(
    loader: yaml.SafeLoader, node: yaml.nodes.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if not isinstance(key, (str, int, float, bool)) or isinstance(key, bool):
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                "unsupported mapping key type",
                key_node.start_mark,
            )
        if key in mapping:
            raise yaml.constructor.ConstructorError(
                "while constructing a mapping",
                node.start_mark,
                f"duplicate key {key!r}",
                key_node.start_mark,
            )
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueSafeLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    _construct_unique_mapping,
)


@dataclass(frozen=True, slots=True)
class NotesGatewayState:
    """Immutable startup state of ``mcp.notes_gateway``."""

    status: Literal["unconfigured", "ready", "config_error"]
    gateway: Any = None
    timeout_seconds: float = DEFAULT_NOTES_GATEWAY_TIMEOUT_SECONDS
    clearance: frozenset[str] = REMOTE_CLEARANCE
    legacy_privacy: str = LEGACY_PRIVACY_FALLBACK
    error_code: str = ""
    search: Callable[[str, int], object] | None = None
    read: Callable[[str], object] | None = None
    close: Callable[[], object] | None = None


def _config_error() -> NotesGatewayState:
    return NotesGatewayState(
        status="config_error",
        gateway=None,
        timeout_seconds=DEFAULT_NOTES_GATEWAY_TIMEOUT_SECONDS,
        clearance=REMOTE_CLEARANCE,
        legacy_privacy=LEGACY_PRIVACY_FALLBACK,
        error_code="config_error",
    )


def _format_clearance(levels: frozenset[str]) -> str:
    return ",".join(lvl for lvl in _CANONICAL_CLEARANCE_ORDER if lvl in levels)


def _parse_gateway_clearance(raw: Any) -> frozenset[str] | None:
    if not isinstance(raw, str) or "\x00" in raw:
        return None
    parts = [part.strip().lower() for part in raw.split(",")]
    if not parts or any(not part for part in parts):
        return None
    resolved: set[str] = set()
    for token in parts:
        if token not in _COMPAT_CLEARANCE_TOKENS:
            return None
        resolved.add("shared" if token == "fleet" else token)
    return frozenset(resolved) if resolved else None


def _parse_gateway_legacy_privacy(raw: Any) -> str | None:
    if not isinstance(raw, str) or "\x00" in raw:
        return None
    norm = raw.strip().lower()
    if norm == "fleet":
        return "shared"
    if norm in PRIVACY_LEVELS:
        return norm
    return None


def _read_vault_yaml_bytes(root: Path) -> bytes | None:
    """Read ``<root>/vault.yaml`` safely without following symlinks; ``None`` if absent."""

    base = Path(root).expanduser()
    vault_yaml = base / "vault.yaml"
    try:
        if vault_yaml.is_symlink():
            raise ValueError("symlink vault.yaml")
        if not vault_yaml.exists():
            return None
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(vault_yaml, flags)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("non-regular vault.yaml")
        if info.st_size > _MAX_VAULT_YAML_BYTES:
            raise ValueError("vault.yaml exceeds size cap")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > _MAX_VAULT_YAML_BYTES:
                raise ValueError("vault.yaml exceeds size cap")
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(fd)


def load_notes_gateway_from_vault(
    root: Path,
    *,
    active_clearance: frozenset[str] = REMOTE_CLEARANCE,
) -> NotesGatewayState:
    """Parse ``vault.yaml`` ``mcp.notes_gateway`` and build the gateway (fail-closed)."""

    try:
        raw_bytes = _read_vault_yaml_bytes(root)
    except (OSError, ValueError):
        return NotesGatewayState(status="unconfigured")
    if raw_bytes is None:
        return NotesGatewayState(status="unconfigured")
    try:
        parsed = yaml.load(raw_bytes.decode("utf-8"), Loader=_UniqueSafeLoader)
    except (UnicodeDecodeError, yaml.YAMLError, RecursionError, ValueError):
        return _config_error()

    if not isinstance(parsed, Mapping):
        return NotesGatewayState(status="unconfigured")
    mcp = parsed.get("mcp")
    if mcp is None:
        return NotesGatewayState(status="unconfigured")
    if not isinstance(mcp, Mapping):
        return NotesGatewayState(status="unconfigured")
    if "notes_gateway" not in mcp or mcp["notes_gateway"] is None:
        return NotesGatewayState(status="unconfigured")

    return _build_notes_gateway_from_mapping(
        mcp["notes_gateway"],
        active_clearance=active_clearance,
    )


def _build_notes_gateway_from_mapping(
    raw_ng: Any,
    *,
    active_clearance: frozenset[str],
) -> NotesGatewayState:
    if not isinstance(raw_ng, Mapping):
        return _config_error()
    if not all(isinstance(k, str) for k in raw_ng):
        return _config_error()
    if not set(raw_ng) <= _ENTRY_KEYS:
        return _config_error()

    factory_spec = raw_ng.get("factory")
    if not isinstance(factory_spec, str) or not _FACTORY_SPEC_RE.fullmatch(factory_spec):
        return _config_error()

    if "options" not in raw_ng:
        options_dict: dict[str, Any] = {}
    else:
        raw_opts = raw_ng["options"]
        if not isinstance(raw_opts, Mapping) or not all(isinstance(k, str) for k in raw_opts):
            return _config_error()
        options_dict = dict(raw_opts)

    raw_timeout = raw_ng.get("timeout_seconds")
    if "timeout_seconds" not in raw_ng:
        timeout_seconds = DEFAULT_NOTES_GATEWAY_TIMEOUT_SECONDS
    else:
        if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
            return _config_error()
        if not 0 < raw_timeout <= MAX_NOTES_GATEWAY_TIMEOUT_SECONDS:
            return _config_error()
        timeout_seconds = float(raw_timeout)

    if "clearance" not in options_dict:
        injected_set = active_clearance & REMOTE_CLEARANCE
        if not injected_set:
            return _config_error()
        options_dict["clearance"] = _format_clearance(injected_set)
        effective_clearance = injected_set
    else:
        parsed_clr = _parse_gateway_clearance(options_dict["clearance"])
        if parsed_clr is None:
            return _config_error()
        if "local-private" in parsed_clr and "local-private" not in active_clearance:
            return _config_error()
        effective_clearance = active_clearance & parsed_clr
        if not effective_clearance:
            return _config_error()
        options_dict["clearance"] = _format_clearance(effective_clearance)

    if "legacy_privacy" not in options_dict:
        legacy_privacy = LEGACY_PRIVACY_FALLBACK
    else:
        parsed_legacy = _parse_gateway_legacy_privacy(options_dict["legacy_privacy"])
        if parsed_legacy is None:
            return _config_error()
        legacy_privacy = parsed_legacy

    close = None
    try:
        gateway = import_factory(factory_spec)(dict(options_dict))
        close = getattr(gateway, "close", None)
        search = getattr(gateway, "search", None)
        read = getattr(gateway, "read", None)
        if (
            not callable(search)
            or not callable(read)
            or (close is not None and not callable(close))
        ):
            raise TypeError("invalid notes gateway protocol")
    except (Exception, SystemExit):  # noqa: BLE001 - keep plugin failures inside startup
        close_notes_gateway(close)
        return _config_error()

    return NotesGatewayState(
        status="ready",
        gateway=gateway,
        timeout_seconds=timeout_seconds,
        clearance=effective_clearance,
        legacy_privacy=legacy_privacy,
        search=search,
        read=read,
        close=close,
    )


def close_notes_gateway(close: object) -> None:
    if callable(close):
        try:
            close()
        except (Exception, SystemExit):  # noqa: BLE001 - keep plugin failures inside shutdown
            pass


class PendingGatewayCall(Generic[T]):
    """Handle to a single non-blocking bounded notes-gateway call."""

    def __init__(self, *, busy: bool = False) -> None:
        self._done = threading.Event()
        self._busy = busy
        self._ok = False
        self._value: Any = None
        self._error: BaseException | None = None
        self.started_monotonic = time.monotonic()
        self._finished_monotonic = 0.0
        if busy:
            self._done.set()

    def _finish_ok(self, value: T) -> None:
        self._ok = True
        self._value = value
        self._finished_monotonic = time.monotonic()

    def _finish_error(self, exc: BaseException) -> None:
        self._ok = False
        self._error = exc
        self._finished_monotonic = time.monotonic()

    @property
    def busy(self) -> bool:
        return self._busy

    def wait(
        self, deadline: float,
    ) -> tuple[Literal["ok", "timeout", "error", "busy"], Any]:
        """Accept only a completion at or before the absolute deadline."""

        if self._busy:
            return "busy", None
        finished = self._done.wait(
            timeout=min(MAX_WAIT_SECONDS, max(0.0, deadline - time.monotonic()))
        )
        if not finished or self._finished_monotonic > deadline:
            return "timeout", None
        if self._ok:
            return "ok", self._value
        return "error", self._error


class BoundedGatewayRunner:
    """Runs notes-gateway calls on bounded daemon threads with non-blocking timeouts."""

    def __init__(self, max_inflight: int = DEFAULT_NOTES_GATEWAY_MAX_INFLIGHT) -> None:
        self._inflight = InflightRegistry()
        self._max_inflight = max(1, int(max_inflight))

    def submit(
        self,
        fn: Callable[[], T],
        *,
        registry: InflightRegistry | None = None,
        key: str = "source:notes",
        total_limit: int | None = None,
        reservation_deadline: float | None = None,
    ) -> PendingGatewayCall[T]:
        registry = self._inflight if registry is None else registry
        limit = self._max_inflight if total_limit is None else total_limit
        if not registry.reserve(key, limit, total_limit, deadline=reservation_deadline):
            return PendingGatewayCall(busy=True)
        pending: PendingGatewayCall[T] = PendingGatewayCall()

        def _worker() -> None:
            try:
                result = fn()
            except BaseException as exc:  # noqa: BLE001
                pending._finish_error(exc)
            else:
                pending._finish_ok(result)
            finally:
                registry.release(key)
                pending._done.set()

        thread = threading.Thread(
            target=_worker,
            name="memfw-notes-gateway",
            daemon=True,
        )
        try:
            thread.start()
        except Exception as exc:
            registry.release(key)
            pending._finish_error(exc)
            pending._done.set()
        return pending

    def run(
        self, fn: Callable[[], T], timeout_seconds: float
    ) -> tuple[Literal["ok", "timeout", "error", "busy"], Any]:
        pending = self.submit(fn)
        return pending.wait(pending.started_monotonic + timeout_seconds)


__all__ = [
    "DEFAULT_NOTES_GATEWAY_MAX_INFLIGHT",
    "DEFAULT_NOTES_GATEWAY_TIMEOUT_SECONDS",
    "MAX_NOTES_GATEWAY_TIMEOUT_SECONDS",
    "BoundedGatewayRunner",
    "NotesGatewayState",
    "PendingGatewayCall",
    "close_notes_gateway",
    "load_notes_gateway_from_vault",
]

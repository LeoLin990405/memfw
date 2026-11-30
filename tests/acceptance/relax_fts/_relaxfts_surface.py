# ruff: noqa: E501  (fixture data and spec quotes are kept on one line)
"""The one place where this suite touches the product API.

Why this module exists
----------------------
The recall spec of ``relax-fts-all-terms`` names the setting
(``recall.fts.term_fallback``), its values, the environment variable and the
``vault.yaml`` key, but it does **not** name the Python entry points.  The
acceptance author is not allowed to read the implementation, so every entry
point the tests need is an **assumption**, and all of them are collected here.
If the delivered code exposes the setting under another name, only this file
has to change -- and that change is a spec gap the planner must close in the
spec, not something the tests may guess silently.

Entry points (spec ``specs/recall/spec.md`` as amended by Leo 2026-11-25, A219-1..4)
-----------------------------------------------------------------------------------
The first MX17 round had to assume these names (A1-A7, spec gaps G1-G5).  The
spec now fixes them, so this round maps the suite onto the spec's names; the
test functions only call the helpers below.

E1  Provider: ``memfw.recall.simple_fts.SimpleFtsProvider(connection, ...,
    term_fallback=None)``.  It resolves only argument > environment > ``off``
    and never reads ``vault.yaml``.
E2  Kernel: ``memfw.recall.kernel.RecallKernel(providers, *, resolvers, ...,
    fts_term_fallback=None)`` -- the second explicit-argument entry.
E3  L0 resolver: ``memfw.ports.fts.resolve_fts_term_fallback(*, explicit,
    environ, config)``; ``config`` is the parsed ``vault.yaml`` mapping, not a
    path.
E4  The ``vault.yaml`` layer is read only by the runtime:
    ``memfw.runtime.runtime.build_runtime(root, fts_term_fallback=None)`` then
    ``Runtime.fts_term_fallback()``, which merges all four layers.  This suite
    reaches the ``vault.yaml`` tier through that public pair on a made-up vault
    directory that contains nothing but ``vault.yaml``.
E5  Key shape: nested under the top-level ``recall:`` mapping,
    ``recall: {fts: {term_fallback: "or"}}``; values must be quoted strings, a
    bare ``off`` (YAML boolean) is rejected.
E6  Configuration error: ``ValueError`` or a subclass (the runtime raises
    ``RecallAdapterError("bad_fts_term_fallback")``); the message names the
    setting and both values and contains neither the input value nor a path.
    Values are case-sensitive and not stripped; an empty environment variable
    counts as unset.
E7  Provider status ``ok`` (not ``unavailable``) = ``available()`` reports ok
    and ``search`` does not raise ``memfw.ports.ProviderUnavailable``
    (unchanged from round 1; the spec still does not name an observer).
"""

from __future__ import annotations

import importlib
import re
import sqlite3
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

#: The value the spec allows.
ALLOWED_VALUES = ("off", "or")
SETTING_NAME = "recall.fts.term_fallback"

_MATCH = re.compile(r"MATCH\s+'((?:[^']|'')*)'", re.IGNORECASE)


class SurfaceMissing(AssertionError):
    """The assumed public entry point is not there on this ref."""


# --------------------------------------------------------------------------- #
# Provider
# --------------------------------------------------------------------------- #
def provider_class() -> Any:
    from memfw.recall.simple_fts import SimpleFtsProvider  # E1

    return SimpleFtsProvider


def make_provider(
    connection: sqlite3.Connection,
    documents: Iterable[tuple[str, str]],
    *,
    term_fallback: str | None = None,
) -> Any:
    """Build the provider over ``documents``.

    ``term_fallback=None`` means "do not pass the argument at all", i.e. the
    exact call a pre-change caller makes.
    """
    cls = provider_class()
    if term_fallback is None:
        provider = cls(connection)
    else:
        provider = cls(connection, term_fallback=term_fallback)  # E1
    for memory_id, body in documents:
        provider.index(memory_id, body)
    return provider


def search(provider: Any, query: str, *, limit: int = 10) -> list[tuple[str, float]]:
    """Search and return ``[(ref, score), ...]`` in the provider's order."""
    from memfw.ports import RecallBudget

    candidates = provider.search(
        query,
        limit=limit,
        budget=RecallBudget(timeout_seconds=5.0),
        tenant="",
        as_of=None,
    )
    return [(c.ref, round(float(c.score), 6)) for c in candidates]


def search_status(provider: Any, query: str) -> tuple[str, list[str]]:
    """``("ok"|"unavailable", refs)`` as defined by E7."""
    from memfw.ports import ProviderUnavailable

    try:
        refs = [ref for ref, _ in search(provider, query)]
    except ProviderUnavailable:
        return "unavailable", []
    availability = provider.available()  # memfw.ports.Availability(available, reason)
    if not availability.available:
        return f"available()={availability!r}", refs
    return "ok", refs


def match_strings(statements: list[str]) -> list[str]:
    """The MATCH expression of every FTS statement in a SQLite trace."""
    found: list[str] = []
    for statement in statements:
        m = _MATCH.search(statement)
        if m:
            found.append(m.group(1).replace("''", "'"))
        elif re.search(r"\bMATCH\b", statement, re.IGNORECASE):
            # A bound-parameter MATCH: count it, the expression is not visible.
            found.append("<bound>")
    return found


# --------------------------------------------------------------------------- #
# Kernel (E2)
# --------------------------------------------------------------------------- #
def make_kernel(provider: Any, *, fts_term_fallback: str | None = None) -> Any:
    """A ``RecallKernel`` over one provider; ``None`` = argument not passed."""
    from memfw.recall.kernel import RecallKernel

    if fts_term_fallback is None:
        return RecallKernel([provider], resolvers={})
    return RecallKernel([provider], resolvers={}, fts_term_fallback=fts_term_fallback)


# --------------------------------------------------------------------------- #
# Resolver (E3, E4)
# --------------------------------------------------------------------------- #
def resolver() -> Callable[..., str]:
    try:
        module = importlib.import_module("memfw.ports.fts")
    except ImportError as exc:
        raise SurfaceMissing(f"此 ref 没有 memfw.ports.fts（规范 A219-1 的 L0 解析入口）：{exc}") from None
    fn = getattr(module, "resolve_fts_term_fallback", None)
    if not callable(fn):
        raise SurfaceMissing("memfw.ports.fts 没有 resolve_fts_term_fallback（规范 A219-1 的 L0 解析入口）")
    return fn


def resolve(explicit: str | None = None, *, vault_root: Path | None = None) -> str:
    """The effective value.

    Without ``vault_root``: the L0 resolver over the process environment and
    no configuration (E3).  With ``vault_root``: the runtime, the only layer
    that reads ``vault.yaml`` (E4).
    """
    import os

    if vault_root is None:
        return resolver()(explicit=explicit, environ=dict(os.environ), config=None)
    try:
        from memfw.runtime.runtime import build_runtime
    except ImportError as exc:
        raise SurfaceMissing(f"此 ref 没有 memfw.runtime.runtime.build_runtime：{exc}") from None
    if explicit is None:
        runtime = build_runtime(vault_root)
    else:
        runtime = build_runtime(vault_root, fts_term_fallback=explicit)
    method = getattr(runtime, "fts_term_fallback", None)
    if not callable(method):
        raise SurfaceMissing("Runtime 没有 fts_term_fallback()（规范 A219-1 的 vault.yaml 合并入口）")
    return method()


def write_vault_yaml(root: Path, value: str) -> Path:
    """A ``vault.yaml`` with only the setting (E5); ``value`` is written as given."""
    path = root / "vault.yaml"
    path.write_text(f"recall:\n  fts:\n    term_fallback: {value}\n", encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# Configuration error (E6)
# --------------------------------------------------------------------------- #
def is_configuration_error(exc: BaseException) -> bool:
    """``ValueError`` or a subclass (spec A219-3)."""
    return isinstance(exc, ValueError)


_PATHISH = re.compile(r"(^|[\s'\"(=:])(/|~/|[A-Za-z]:\\)[^\s'\"]*")


def contains_path(message: str, *extra: str) -> bool:
    """True when ``message`` shows a filesystem path.

    Any absolute POSIX/Windows path or ``~/`` path counts, and so does any of
    ``extra`` (for example the temporary vault root of the test).
    """
    if _PATHISH.search(message):
        return True
    return any(e and e in message for e in extra)

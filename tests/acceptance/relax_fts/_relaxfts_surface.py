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

Assumptions (each one is listed as a spec gap in the MX17 report)
-----------------------------------------------------------------
A1  The FTS provider is the public ``memfw.recall.simple_fts.SimpleFtsProvider``
    (the proposal names the ``simple_fts`` query path; the 0.6.0 punctuation
    suite uses the same class).
A2  "Explicit argument" = keyword argument ``term_fallback=`` of
    ``SimpleFtsProvider(connection, ...)``.
A3  "Recall setup" for this provider = constructing it.  An invalid value
    coming from the environment is accepted as rejected if the configuration
    error is raised either by the constructor or, at the latest, by the first
    ``search`` call.
A4  The resolution order (argument, environment, ``vault.yaml``, default) is
    observable through a public resolver function
    ``resolve_term_fallback(explicit=None, *, vault_root=None) -> str``, looked
    up in ``memfw.recall.simple_fts`` and then ``memfw.recall``.  The provider
    takes a SQLite connection, not a vault root, so the ``vault.yaml`` tier can
    only be reached through such a resolver.
A5  The ``vault.yaml`` key ``recall.fts.term_fallback`` is the nested mapping
    ``recall: {fts: {term_fallback: ...}}``.
A6  "Configuration error" = an exception that is a ``ValueError`` or whose
    class name contains ``Config``.  A ``TypeError`` for an unknown keyword is
    *not* one.
A7  Provider status ``ok`` (not ``unavailable``) = ``available()`` reports ok
    and ``search`` does not raise ``memfw.ports.ProviderUnavailable``.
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
    from memfw.recall.simple_fts import SimpleFtsProvider  # A1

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
        provider = cls(connection, term_fallback=term_fallback)  # A2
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
    """``("ok"|"unavailable", refs)`` as defined by assumption A7."""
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
# Resolver (A4)
# --------------------------------------------------------------------------- #
def resolver() -> Callable[..., str]:
    for module_name in ("memfw.recall.simple_fts", "memfw.recall"):
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        fn = getattr(module, "resolve_term_fallback", None)
        if callable(fn):
            return fn
    raise SurfaceMissing(
        "找不到公开的设置解析入口：memfw.recall.simple_fts / memfw.recall 都没有 "
        "resolve_term_fallback（规范缺口 A4：spec 没写这个入口叫什么）"
    )


def resolve(explicit: str | None = None, *, vault_root: Path | None = None) -> str:
    fn = resolver()
    if vault_root is None:
        return fn(explicit)
    return fn(explicit, vault_root=vault_root)


def write_vault_yaml(root: Path, value: str) -> Path:
    """A ``vault.yaml`` with only the setting (A5)."""
    path = root / "vault.yaml"
    path.write_text(f"recall:\n  fts:\n    term_fallback: {value}\n", encoding="utf-8")
    return path


# --------------------------------------------------------------------------- #
# Configuration error (A6)
# --------------------------------------------------------------------------- #
def is_configuration_error(exc: BaseException) -> bool:
    if isinstance(exc, TypeError):
        return False
    return isinstance(exc, ValueError) or "config" in type(exc).__name__.lower()


_PATHISH = re.compile(r"(^|[\s'\"(=:])(/|~/|[A-Za-z]:\\)[^\s'\"]*")


def contains_path(message: str, *extra: str) -> bool:
    """True when ``message`` shows a filesystem path.

    Any absolute POSIX/Windows path or ``~/`` path counts, and so does any of
    ``extra`` (for example the temporary vault root of the test).
    """
    if _PATHISH.search(message):
        return True
    return any(e and e in message for e in extra)

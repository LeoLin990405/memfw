"""Minimal RecallProvider skeleton for D2 (full matching implemented in D4)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from ._ports import (
    AdapterSpec,
    Availability,
    Candidate,
    ProviderUnavailable,
    RecallBudget,
)
from .config import DEFAULT_NAME, NotebookCatalogConfig, parse_config


class NotebookCatalogProvider:
    """Read-only recall provider over a local notebook catalog snapshot."""

    def __init__(self, config: NotebookCatalogConfig) -> None:
        self.config = config
        self.name = config.name

    def available(self) -> Availability:
        return Availability.missing("unavailable")

    def search(
        self,
        query: str,
        *,
        limit: int,
        budget: RecallBudget,
        tenant: str,
        as_of: datetime | None,
    ) -> tuple[Candidate, ...]:
        del query, limit, budget, tenant, as_of
        raise ProviderUnavailable("unavailable", code="unavailable")


def factory(settings: Mapping[str, Any] | None = None) -> NotebookCatalogProvider:
    """Construct a ``NotebookCatalogProvider`` from validated adapter options."""

    return NotebookCatalogProvider(parse_config(settings))


SPEC = AdapterSpec(
    name=DEFAULT_NAME,
    kind="recall",
    factory=factory,
    version="0.1.0",
    source="memfw",
    license="Apache-2.0",
)

__all__ = ["NotebookCatalogProvider", "SPEC", "factory"]

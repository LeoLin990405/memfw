"""Read-only notebook catalog adapter for memfw (external package)."""

from __future__ import annotations

from .config import (
    ALLOWED_OPTION_KEYS,
    ALLOWED_PRIVACY_VALUES,
    DEFAULT_MAX_AGE_HOURS,
    DEFAULT_NAME,
    DEFAULT_PRIVACY,
    DEFAULT_STALE_AFTER_HOURS,
    NotebookCatalogConfig,
    build_notebook_url,
    extract_notebook_id,
    parse_config,
    resolve_configured_privacy,
    validate_link_template,
)
from .provider import SPEC, NotebookCatalogProvider, factory

__all__ = [
    "ALLOWED_OPTION_KEYS",
    "ALLOWED_PRIVACY_VALUES",
    "DEFAULT_MAX_AGE_HOURS",
    "DEFAULT_NAME",
    "DEFAULT_PRIVACY",
    "DEFAULT_STALE_AFTER_HOURS",
    "NotebookCatalogConfig",
    "NotebookCatalogProvider",
    "SPEC",
    "build_notebook_url",
    "extract_notebook_id",
    "factory",
    "parse_config",
    "resolve_configured_privacy",
    "validate_link_template",
]

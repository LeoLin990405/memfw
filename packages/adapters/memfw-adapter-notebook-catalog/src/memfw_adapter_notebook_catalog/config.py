"""Configuration value object and fail-closed validation for notebook catalog recall.

Standard library + L0 ports only (``._ports``). Validates all settings fail-closed
at construction before any filesystem snapshot is read.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote

from ._ports import check_name

DEFAULT_NAME: Final[str] = "notebooks"
DEFAULT_PRIVACY: Final[str] = "local-private"
DEFAULT_STALE_AFTER_HOURS: Final[float] = 48.0
DEFAULT_MAX_AGE_HOURS: Final[float] = 168.0

ALLOWED_PRIVACY_VALUES: Final[frozenset[str]] = frozenset({"public", "shared", "local-private"})
IGNORED_INJECTED_KEYS: Final[frozenset[str]] = frozenset({"vault", "embedder"})
ALLOWED_OPTION_KEYS: Final[frozenset[str]] = frozenset(
    {
        "snapshot_dir",
        "privacy",
        "stale_after_hours",
        "max_age_hours",
        "link_template",
        "name",
    }
)


def resolve_configured_privacy(raw: Any) -> str:
    """Return ``raw`` when it is an exact allowed privacy token, else ``local-private``."""

    if type(raw) is str and raw in ALLOWED_PRIVACY_VALUES:
        return raw
    return DEFAULT_PRIVACY


def validate_link_template(raw: Any) -> str | None:
    """Validate an optional deep-link template containing exactly one ``{id}`` placeholder."""

    if raw is None:
        return None
    if not isinstance(raw, str) or not raw:
        raise ValueError("bad_link_template")
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in raw):
        raise ValueError("bad_link_template")
    if raw.count("{id}") != 1:
        raise ValueError("bad_link_template")
    remainder = raw.replace("{id}", "")
    if "{" in remainder or "}" in remainder:
        raise ValueError("bad_link_template")
    return raw


def extract_notebook_id(notebook_name: str) -> str:
    """Extract the bare notebook identifier following ``notebooks/``."""

    if "notebooks/" in notebook_name:
        return notebook_name.rsplit("notebooks/", 1)[1]
    return notebook_name


def build_notebook_url(link_template: str | None, notebook_name: str) -> str | None:
    """Render a deep link for ``notebook_name`` when ``link_template`` is configured."""

    if link_template is None:
        return None
    encoded_id = quote(extract_notebook_id(notebook_name), safe="-_.~")
    return link_template.replace("{id}", encoded_id)


def _positive_finite_hours(raw: Any, error_code: str) -> float:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(error_code)
    value = float(raw)
    if not math.isfinite(value) or value <= 0.0:
        raise ValueError(error_code)
    return value


def _validate_snapshot_dir(raw: Any) -> Path:
    if isinstance(raw, str):
        if not raw.strip() or "\x00" in raw:
            raise ValueError("missing_snapshot_dir")
        return Path(raw).expanduser()
    if isinstance(raw, Path):
        text = str(raw)
        if not text.strip() or "\x00" in text:
            raise ValueError("missing_snapshot_dir")
        return raw.expanduser()
    raise ValueError("missing_snapshot_dir")


def _validate_name(raw: Any) -> str:
    if not isinstance(raw, str):
        raise ValueError("bad_name")
    try:
        return check_name(raw, what="name")
    except ValueError:
        raise ValueError("bad_name") from None


@dataclass(frozen=True, slots=True)
class NotebookCatalogConfig:
    """Validated immutable configuration for ``NotebookCatalogProvider``."""

    snapshot_dir: Path
    name: str = DEFAULT_NAME
    privacy: str = DEFAULT_PRIVACY
    stale_after_hours: float = DEFAULT_STALE_AFTER_HOURS
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS
    link_template: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "snapshot_dir", _validate_snapshot_dir(self.snapshot_dir))
        object.__setattr__(self, "name", _validate_name(self.name))
        object.__setattr__(self, "privacy", resolve_configured_privacy(self.privacy))
        object.__setattr__(
            self,
            "stale_after_hours",
            _positive_finite_hours(self.stale_after_hours, "bad_stale_after_hours"),
        )
        object.__setattr__(
            self,
            "max_age_hours",
            _positive_finite_hours(self.max_age_hours, "bad_max_age_hours"),
        )
        object.__setattr__(self, "link_template", validate_link_template(self.link_template))


def parse_config(settings: Mapping[str, Any] | None) -> NotebookCatalogConfig:
    """Parse and fail-closed validate an adapter settings mapping."""

    if settings is None:
        raise ValueError("missing_snapshot_dir")
    if not isinstance(settings, Mapping):
        raise ValueError("bad_settings")
    for key in settings:
        if not isinstance(key, str) or (
            key not in ALLOWED_OPTION_KEYS and key not in IGNORED_INJECTED_KEYS
        ):
            raise ValueError("unknown_option")

    snapshot_dir = _validate_snapshot_dir(settings.get("snapshot_dir"))
    name = _validate_name(settings["name"]) if "name" in settings else DEFAULT_NAME
    privacy = resolve_configured_privacy(settings.get("privacy"))
    stale_after_hours = (
        _positive_finite_hours(settings["stale_after_hours"], "bad_stale_after_hours")
        if "stale_after_hours" in settings
        else DEFAULT_STALE_AFTER_HOURS
    )
    max_age_hours = (
        _positive_finite_hours(settings["max_age_hours"], "bad_max_age_hours")
        if "max_age_hours" in settings
        else DEFAULT_MAX_AGE_HOURS
    )
    link_template = validate_link_template(settings.get("link_template"))

    return NotebookCatalogConfig(
        snapshot_dir=snapshot_dir,
        name=name,
        privacy=privacy,
        stale_after_hours=stale_after_hours,
        max_age_hours=max_age_hours,
        link_template=link_template,
    )


__all__ = [
    "ALLOWED_OPTION_KEYS",
    "ALLOWED_PRIVACY_VALUES",
    "DEFAULT_MAX_AGE_HOURS",
    "DEFAULT_NAME",
    "DEFAULT_PRIVACY",
    "DEFAULT_STALE_AFTER_HOURS",
    "IGNORED_INJECTED_KEYS",
    "NotebookCatalogConfig",
    "build_notebook_url",
    "extract_notebook_id",
    "parse_config",
    "resolve_configured_privacy",
    "validate_link_template",
]

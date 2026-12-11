"""Configuration value object, fail-closed validation, and shared testing clock.

Standard library only. Validates adapter settings fail-closed before any
filesystem snapshot is read, while allowing invalid ``snapshot_dir`` values to
load as ``None`` so recall degrades cleanly at query time.
"""

from __future__ import annotations

import math
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final
from urllib.parse import quote

DEFAULT_NAME: Final[str] = "notebooks"
DEFAULT_PRIVACY: Final[str] = "local-private"
DEFAULT_STALE_AFTER_HOURS: Final[float] = 48.0
DEFAULT_MAX_AGE_HOURS: Final[float] = 168.0
TESTING_GATE_ENV: Final[str] = "MEMFW_TESTING"
TEST_NOW_ENV: Final[str] = "MEMFW_TEST_NOW"

ALLOWED_PRIVACY_VALUES: Final[frozenset[str]] = frozenset({"public", "shared", "local-private"})
IGNORED_INJECTED_KEYS: Final[frozenset[str]] = frozenset({"vault", "embedder"})
ALLOWED_OPTION_KEYS: Final[frozenset[str]] = frozenset(
    {
        "snapshot_dir",
        "privacy",
        "stale_after_hours",
        "max_age_hours",
        "link_template",
    }
)


def parse_iso_utc_strict(value: str) -> datetime:
    """Parse an ISO-8601 UTC or offset timestamp strictly into a UTC ``datetime``."""

    if not isinstance(value, str) or not value or value.strip() != value:
        raise ValueError("bad_timestamp")
    if "T" not in value and "t" not in value and " " not in value:
        raise ValueError("bad_timestamp")
    normalized = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        raise ValueError("bad_timestamp") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("bad_timestamp")
    return parsed.astimezone(UTC)


def resolve_testing_now(
    *,
    cli_now: str | None = None,
    env_var: str | None = None,
    env: Mapping[str, str] | None = None,
    system_now: Callable[[], datetime] | None = None,
) -> datetime:
    """Resolve current UTC time, activating a test timestamp only when ``MEMFW_TESTING=1``.

    When ``MEMFW_TESTING == "1"`` in ``env`` (defaulting to ``os.environ``):
    - a non-empty ``cli_now`` is parsed strictly and returned;
    - otherwise, if ``env_var`` is set to a non-empty string in ``env``, it is
      parsed strictly and returned.

    In all other cases test timestamps are ignored and ``system_now()``
    (defaulting to ``datetime.now(UTC)``) is returned.
    """

    active_env: Mapping[str, str] = os.environ if env is None else env
    if active_env.get(TESTING_GATE_ENV) == "1":
        if cli_now is not None and cli_now != "":
            return parse_iso_utc_strict(cli_now)
        if env_var is not None:
            raw = active_env.get(env_var)
            if isinstance(raw, str) and raw != "":
                return parse_iso_utc_strict(raw)
    now = datetime.now(UTC) if system_now is None else system_now()
    if now.tzinfo is None or now.utcoffset() is None:
        return now.replace(tzinfo=UTC)
    return now.astimezone(UTC)


def resolve_configured_privacy(raw: Any) -> str:
    """Return ``raw`` only when it is an exact allowed privacy token, else ``local-private``."""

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


def _normalize_snapshot_dir(raw: Any) -> Path | None:
    if type(raw) is str:
        if not raw.strip() or "\x00" in raw:
            return None
        try:
            return Path(raw).expanduser()
        except RuntimeError:
            return None
    if isinstance(raw, Path):
        text = str(raw)
        if not text.strip() or "\x00" in text:
            return None
        try:
            return raw.expanduser()
        except RuntimeError:
            return None
    return None


@dataclass(frozen=True, slots=True)
class NotebookCatalogConfig:
    """Validated immutable configuration for ``NotebookCatalogProvider``."""

    snapshot_dir: Path | None = None
    name: str = DEFAULT_NAME
    privacy: str = DEFAULT_PRIVACY
    stale_after_hours: float = DEFAULT_STALE_AFTER_HOURS
    max_age_hours: float = DEFAULT_MAX_AGE_HOURS
    link_template: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "snapshot_dir", _normalize_snapshot_dir(self.snapshot_dir))
        if type(self.name) is not str or self.name != DEFAULT_NAME:
            raise ValueError("bad_name")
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
        return NotebookCatalogConfig(snapshot_dir=None)
    if not isinstance(settings, Mapping):
        raise ValueError("bad_settings")
    for key in settings:
        if not isinstance(key, str) or (
            key not in ALLOWED_OPTION_KEYS and key not in IGNORED_INJECTED_KEYS
        ):
            raise ValueError("unknown_option")

    snapshot_dir = _normalize_snapshot_dir(settings.get("snapshot_dir"))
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
        name=DEFAULT_NAME,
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
    "TESTING_GATE_ENV",
    "TEST_NOW_ENV",
    "NotebookCatalogConfig",
    "build_notebook_url",
    "extract_notebook_id",
    "parse_config",
    "parse_iso_utc_strict",
    "resolve_configured_privacy",
    "resolve_testing_now",
    "validate_link_template",
]

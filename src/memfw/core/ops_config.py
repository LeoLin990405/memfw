"""Local operational configuration boundary: ``vault.yaml`` and ``MEMFW_*`` env vars.

Configuration boundary (K3 P0-5, ``local-ops-config-separation``):

- **Portable vault / interface settings** live in ``<vault>/vault.yaml`` and
  ``MEMFW_*`` environment variables (mode ``0600`` when stored in an env file):
  ``MEMFW_ACTOR``, ``MEMFW_CACHE_DIR``, ``runtime.status.*``,
  ``runtime.ontology.concepts_dir``, and ``capture.git.*``.
- **Host-specific operational topology** (remote hostnames, NAS mount paths,
  GFS retention schedules, backup targets, concrete systemd/launchd units)
  belongs strictly in unversioned, host-local ``0600`` ``ops.toml`` /
  ``pipeline.toml`` files outside the public repository.

Every default in this module is ``None`` or a neutral numeric threshold so no
personal username, email, hostname, or filesystem path ever enters the public
codebase.
"""

from __future__ import annotations

import json
import math
import os
import re
import stat
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from .vault_yaml import VaultYamlSnapshot, read_vault_yaml

ACTOR_ENV: Final = "MEMFW_ACTOR"
CACHE_DIR_ENV: Final = "MEMFW_CACHE_DIR"

DEFAULT_STALE_AFTER_HOURS: Final[float] = 24.0
DEFAULT_BACKLOG_MIN_DAYS: Final[float] = 7.0

_STATUS_KEYS: Final = frozenset({"pipeline_state_dir", "stale_after_hours", "backlog_min_days"})
_ONTOLOGY_KEYS: Final = frozenset({"concepts_dir"})
_CAPTURE_GIT_KEYS: Final = frozenset({"author_name", "author_email"})

_MAX_PATH_LEN: Final = 4096
_MAX_ACTOR_LEN: Final = 128
_MAX_AUTHOR_NAME_LEN: Final = 128
_MAX_AUTHOR_EMAIL_LEN: Final = 254
_MAX_PIPELINE_STATUS_BYTES: Final = 65_536
_MAX_PIPELINE_STAGES: Final = 64

_STAGE_NAME_RE: Final = re.compile(r"^[a-z][a-z0-9_-]{0,63}$")
_SAFE_TIME_RE: Final = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z$")
_EMAIL_RE: Final = re.compile(
    r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+"
    r"@[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)+$"
)
_CONTROL_RE: Final = re.compile(r"[\x00-\x1f\x7f]")
_HEALTHY_RESULTS: Final = frozenset({"ok", "published", "unchanged", "skipped", "busy"})
_UNHEALTHY_STATUSES: Final = frozenset({"failed", "error", "unhealthy", "degraded"})
_STAGE_STATES: Final = _HEALTHY_RESULTS | _UNHEALTHY_STATUSES | {
    "running", "publishing", "ready", "never_run",
}
_STAGE_FAILURES: Final = frozenset({
    "setup_error", "inputs_unavailable", "build_failed", "verify_failed", "shrink_refused",
    "publish_failed", "post_publish_failed", "status_unreadable", "unreadable_status",
})
_STAGE_WARNINGS: Final = frozenset({
    "status_unreadable", "previous_artifact_restored", "freshness_unavailable", "extra_rejected",
})
_STAGE_COUNT_KEYS: Final = frozenset({"items", "skipped"})


@dataclass(frozen=True, slots=True)
class StatusConfig:
    """``runtime.status`` settings from ``vault.yaml``."""

    pipeline_state_dir: Path | None = None
    stale_after_hours: float = DEFAULT_STALE_AFTER_HOURS
    backlog_min_days: float = DEFAULT_BACKLOG_MIN_DAYS


@dataclass(frozen=True, slots=True)
class OntologyConfig:
    """``runtime.ontology`` settings from ``vault.yaml``."""

    concepts_dir: Path | None = None


@dataclass(frozen=True, slots=True)
class CaptureGitConfig:
    """``capture.git`` commit identity overrides (zero personal defaults)."""

    author_name: str | None = None
    author_email: str | None = None


@dataclass(frozen=True, slots=True)
class LocalOpsConfig:
    """Aggregated local operational settings parsed from ``vault.yaml`` and env."""

    actor: str | None = None
    cache_dir: Path | None = None
    status: StatusConfig = field(default_factory=StatusConfig)
    ontology: OntologyConfig = field(default_factory=OntologyConfig)
    capture_git: CaptureGitConfig = field(default_factory=CaptureGitConfig)


def _check_mapping_keys(mapping: Mapping[Any, Any], allowed: frozenset[str], name: str) -> None:
    keys: set[str] = set()
    for key in mapping:
        if not isinstance(key, str):
            raise ValueError(f"{name} keys must be strings")
        keys.add(key)
    unknown = sorted(keys - allowed)
    if unknown:
        raise ValueError(f"unknown {name} keys: {', '.join(unknown)}")


def _validate_clean_text(value: Any, *, field_name: str, max_len: int) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{field_name} must be a string")
    if "\x00" in value:
        raise ValueError(f"{field_name} must not contain control characters")
    trimmed = value.strip()
    if not trimmed:
        return None
    if _CONTROL_RE.search(value):
        raise ValueError(f"{field_name} must not contain control characters")
    if len(trimmed) > max_len:
        raise ValueError(f"{field_name} exceeds maximum length ({max_len})")
    return trimmed


def resolve_actor(
    explicit: str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    default: str | None = None,
) -> str | None:
    """Resolve operator/actor identity: explicit arg > ``MEMFW_ACTOR`` > ``default``.

    Empty and whitespace-only values are treated as unset. Returns ``None`` by
    default so no personal username is ever hardcoded.
    """

    cleaned_explicit = _validate_clean_text(explicit, field_name="actor", max_len=_MAX_ACTOR_LEN)
    if cleaned_explicit is not None:
        return cleaned_explicit
    env = os.environ if environ is None else environ
    cleaned_env = _validate_clean_text(
        env.get(ACTOR_ENV), field_name=ACTOR_ENV, max_len=_MAX_ACTOR_LEN
    )
    if cleaned_env is not None:
        return cleaned_env
    return _validate_clean_text(default, field_name="actor default", max_len=_MAX_ACTOR_LEN)


def _check_path_syntax(value: Any, *, field_name: str) -> str:
    if isinstance(value, Path):
        text = str(value)
    elif isinstance(value, str):
        text = value
    else:
        raise ValueError(f"{field_name} must be a path string")
    if _CONTROL_RE.search(text):
        raise ValueError(f"{field_name} must not contain control characters")
    trimmed = text.strip()
    if not trimmed:
        raise ValueError(f"{field_name} must not be empty")
    if len(trimmed) > _MAX_PATH_LEN:
        raise ValueError(f"{field_name} exceeds maximum path length")
    if ".." in Path(trimmed).parts:
        raise ValueError(f"{field_name} must not contain '..' path traversal segments")
    return trimmed


def _expand_path_checked(trimmed: str, *, field_name: str) -> Path:
    expanded = Path(trimmed).expanduser()
    if trimmed.startswith("~") and (
        not expanded.is_absolute() or (expanded.parts and expanded.parts[0].startswith("~"))
    ):
        raise ValueError(f"{field_name} could not expand home prefix")
    if ".." in expanded.parts:
        raise ValueError(f"{field_name} must not contain '..' path traversal segments")
    return expanded


def _no_symlink_from(root: Path, target: Path) -> bool:
    """True when ``target`` and every component below ``root`` are not symlinks."""

    try:
        rel = target.relative_to(root)
    except ValueError:
        return False
    current = root
    for part in rel.parts:
        current = current / part
        if current.is_symlink():
            return False
    return True


def _has_non_os_symlink_component(path: Path) -> bool:
    """Detect symlinked components while tolerating macOS top-level /tmp and /var aliases."""

    if path.is_symlink():
        return True
    parts = path.parts
    if not parts:
        return False
    current = Path(parts[0])
    for idx, part in enumerate(parts[1:], start=1):
        current = current / part
        if not current.is_symlink():
            continue
        # macOS mounts /tmp -> private/tmp and /var -> private/var at depth 1.
        if idx == 1 and str(current) in {"/tmp", "/var", "/etc"}:
            continue
        return True
    return False


class PathInsideVaultError(ValueError):
    """A configured path is within the vault, including through an alias."""


def directory_identity(path: Path) -> tuple[int, int] | None:
    """Return a directory's device and inode, if it already exists."""

    try:
        metadata = path.stat()
    except FileNotFoundError:
        return None
    return metadata.st_dev, metadata.st_ino


@contextmanager
def open_directory_outside_vault(
    path: Path, vault_identity: tuple[int, int] | None, *, create_missing: bool = False,
) -> Iterator[int | None]:
    """Walk an absolute directory path via fds and refuse the vault before any mkdir.

    A read-only walk yields None at the first missing component. A creating walk
    makes missing directories with mode 0700 and yields the opened destination.
    """

    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    directory_fd = os.open(path.anchor, flags)
    try:
        parts = iter(path.parts[1:])
        while True:
            if vault_identity is not None:
                metadata = os.fstat(directory_fd)
                if (metadata.st_dev, metadata.st_ino) == vault_identity:
                    raise PathInsideVaultError
            name = next(parts, None)
            if name is None:
                break
            try:
                child_fd = os.open(name, flags, dir_fd=directory_fd)
            except FileNotFoundError:
                if not create_missing:
                    yield None
                    return
                try:
                    os.mkdir(name, 0o700, dir_fd=directory_fd)
                except FileExistsError:
                    # Another writer created this entry. Verify it on open.
                    pass
                child_fd = os.open(name, flags, dir_fd=directory_fd)
            previous_fd, directory_fd = directory_fd, child_fd
            os.close(previous_fd)
        yield directory_fd
    finally:
        os.close(directory_fd)


def _safe_dir_path(
    raw: Any,
    *,
    root: Path,
    field_name: str,
    allow_vault_root: bool = True,
) -> Path:
    trimmed = _check_path_syntax(raw, field_name=field_name)
    expanded = _expand_path_checked(trimmed, field_name=field_name)
    base = Path(root)
    resolved_base = base.resolve()
    if expanded.is_absolute():
        if _has_non_os_symlink_component(expanded):
            raise ValueError(f"{field_name} must not traverse a symlink")
        resolved_candidate = expanded.resolve()
        if not allow_vault_root and resolved_candidate == resolved_base:
            raise ValueError(f"{field_name} must not point to the vault root itself")
        return expanded
    candidate = base / expanded
    if not _no_symlink_from(base, candidate):
        raise ValueError(f"{field_name} must not traverse a symlink")
    resolved_candidate = candidate.resolve()
    if not (
        resolved_candidate == resolved_base
        or resolved_candidate.is_relative_to(resolved_base)
    ):
        raise ValueError(f"{field_name} escapes vault root")
    if not allow_vault_root and resolved_candidate == resolved_base:
        raise ValueError(f"{field_name} must not point to the vault root itself")
    return candidate


def resolve_cache_dir(
    explicit: Path | str | None = None,
    *,
    environ: Mapping[str, str] | None = None,
    vault_root: Path | None = None,
) -> Path | None:
    """Resolve ``MEMFW_CACHE_DIR`` (or an explicit path) with safe-path checks.

    Unset, empty, or space-only values return ``None`` so callers preserve their
    original default directory. Control characters, relative paths, ``..``
    segments, symlinks, and paths inside ``vault_root`` are rejected.
    """

    raw: Any
    source_name: str
    if explicit is not None:
        if isinstance(explicit, str):
            if _CONTROL_RE.search(explicit):
                raise ValueError("cache_dir must not contain control characters")
            raw = None if not explicit.strip() else explicit
        else:
            raw = explicit
        source_name = "cache_dir"
    else:
        raw = None
        source_name = CACHE_DIR_ENV
    if raw is None:
        env = os.environ if environ is None else environ
        env_raw = env.get(CACHE_DIR_ENV)
        if env_raw is None:
            return None
        if isinstance(env_raw, str):
            if _CONTROL_RE.search(env_raw):
                raise ValueError(f"{CACHE_DIR_ENV} must not contain control characters")
            if not env_raw.strip():
                return None
        raw = env_raw
        source_name = CACHE_DIR_ENV

    trimmed = _check_path_syntax(raw, field_name=source_name)
    candidate = _expand_path_checked(trimmed, field_name=source_name)
    if not candidate.is_absolute():
        raise ValueError(f"{source_name} must be an absolute path")
    if not _no_symlink_from(Path(candidate.anchor), candidate):
        raise ValueError(f"{source_name} must not traverse a symlink")
    if vault_root is not None:
        resolved_vault = Path(vault_root).expanduser().resolve()
        directory = Path("/", *candidate.parts[1:]) if candidate.anchor == "//" else candidate
        if directory.is_relative_to(resolved_vault):
            raise PathInsideVaultError(f"{source_name} must live outside the vault root")
        try:
            with open_directory_outside_vault(directory, directory_identity(resolved_vault)):
                pass
        except PathInsideVaultError as exc:
            raise PathInsideVaultError(f"{source_name} must live outside the vault root") from exc
        except OSError as exc:
            raise ValueError(f"{source_name} must be a traversable directory path") from exc
    return candidate


def cache_path_inside_vault(candidate: Path, vault_root: Path) -> bool:
    """True when ``candidate`` is the vault or inside it, including an alias.

    The boundary is the resolved real path. A symlink that only relocates the
    cache is not a vault crossing. Walking the unresolved path with
    ``O_NOFOLLOW`` would raise ``NotADirectoryError`` on that symlink.
    A resolved path that already sits under the vault returns without opening
    any child. An alias is detected by walking only until the vault directory
    itself; the walk does not list the vault.
    """

    resolved_vault = Path(vault_root).expanduser().resolve()
    raw = Path(candidate).expanduser()
    directory = Path("/", *raw.parts[1:]) if raw.anchor == "//" else raw
    try:
        lexical = directory.resolve()
    except OSError:
        lexical = directory
    if lexical == resolved_vault or lexical.is_relative_to(resolved_vault):
        return True
    try:
        with open_directory_outside_vault(lexical, directory_identity(resolved_vault)):
            return False
    except PathInsideVaultError:
        return True


def attachment_projection_cache_root(
    vault_root: Path,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path | None:
    """Cache root for an attachment projection, or None if one cannot legally exist.

    An explicit ``MEMFW_CACHE_DIR`` inside the vault still raises
    ``PathInsideVaultError``. None means the default cache would sit inside
    the vault, so callers have no cleanup target and must not walk there.
    """

    from .local_data import DATA_ROOT

    explicit = resolve_cache_dir(environ=environ, vault_root=vault_root)
    if explicit is not None:
        return explicit
    # Same real path as ``cache_root``: follow a symlink that relocates
    # ``~/.local``, ``share``, or ``memfw`` before deciding it sits in the vault.
    default_cache = (Path.home().expanduser().resolve() / DATA_ROOT).resolve()
    vault_resolved = Path(vault_root).expanduser().resolve()
    if default_cache == vault_resolved or default_cache.is_relative_to(vault_resolved):
        return None
    if cache_path_inside_vault(default_cache, vault_root):
        return None
    return default_cache


def _positive_finite_float(raw: Any, *, field_name: str, default: float) -> float:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError(f"{field_name} must be a positive finite number")
    try:
        value = float(raw)
    except OverflowError as exc:
        raise ValueError(f"{field_name} must be a positive finite number") from exc
    if not math.isfinite(value) or value <= 0.0:
        raise ValueError(f"{field_name} must be a positive finite number")
    return value


def parse_status_config(config: Mapping[str, Any] | None, *, root: Path) -> StatusConfig:
    """Parse and validate ``runtime.status`` from a ``vault.yaml`` mapping."""

    if config is None:
        return StatusConfig()
    if not isinstance(config, Mapping):
        raise ValueError("vault config must be a mapping")
    runtime = config.get("runtime")
    if runtime is None:
        return StatusConfig()
    if not isinstance(runtime, Mapping):
        raise ValueError("runtime must be a mapping")
    status = runtime.get("status")
    if status is None:
        return StatusConfig()
    if not isinstance(status, Mapping):
        raise ValueError("runtime.status must be a mapping")
    _check_mapping_keys(status, _STATUS_KEYS, "runtime.status")

    raw_state_dir = status.get("pipeline_state_dir")
    state_dir = (
        None
        if raw_state_dir is None
        else _safe_dir_path(
            raw_state_dir, root=root, field_name="runtime.status.pipeline_state_dir"
        )
    )
    stale_after_hours = _positive_finite_float(
        status.get("stale_after_hours"),
        field_name="runtime.status.stale_after_hours",
        default=DEFAULT_STALE_AFTER_HOURS,
    )
    backlog_min_days = _positive_finite_float(
        status.get("backlog_min_days"),
        field_name="runtime.status.backlog_min_days",
        default=DEFAULT_BACKLOG_MIN_DAYS,
    )
    return StatusConfig(
        pipeline_state_dir=state_dir,
        stale_after_hours=stale_after_hours,
        backlog_min_days=backlog_min_days,
    )


def parse_ontology_config(config: Mapping[str, Any] | None, *, root: Path) -> OntologyConfig:
    """Parse and validate ``runtime.ontology`` from a ``vault.yaml`` mapping."""

    if config is None:
        return OntologyConfig()
    if not isinstance(config, Mapping):
        raise ValueError("vault config must be a mapping")
    runtime = config.get("runtime")
    if runtime is None:
        return OntologyConfig()
    if not isinstance(runtime, Mapping):
        raise ValueError("runtime must be a mapping")
    ontology = runtime.get("ontology")
    if ontology is None:
        return OntologyConfig()
    if not isinstance(ontology, Mapping):
        raise ValueError("runtime.ontology must be a mapping")
    _check_mapping_keys(ontology, _ONTOLOGY_KEYS, "runtime.ontology")

    raw_concepts = ontology.get("concepts_dir")
    concepts_dir = (
        None
        if raw_concepts is None
        else _safe_dir_path(
            raw_concepts,
            root=root,
            field_name="runtime.ontology.concepts_dir",
            allow_vault_root=False,
        )
    )
    return OntologyConfig(concepts_dir=concepts_dir)


def _read_regular_bytes(path: Path, *, max_bytes: int, dir_fd: int | None = None) -> bytes | None:
    flags = (
        os.O_RDONLY
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(path, flags, dir_fd=dir_fd)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            return None
        with os.fdopen(fd, "rb") as stream:
            fd = -1
            raw = stream.read(max_bytes + 1)
    except OSError:
        return None
    finally:
        if fd >= 0:
            os.close(fd)
    return None if len(raw) > max_bytes else raw


def resolve_concepts_dir(vault: Path, *, snapshot: VaultYamlSnapshot | None = None) -> Path:
    """Resolve the vault's concepts directory (``runtime.ontology.concepts_dir`` or default)."""

    root = Path(vault)
    snapshot = read_vault_yaml(root) if snapshot is None else snapshot
    configured = parse_ontology_config(snapshot.checked_config(), root=root).concepts_dir
    return configured if configured is not None else root / "concepts"


def parse_capture_git_config(config: Mapping[str, Any] | None) -> CaptureGitConfig:
    """Parse and validate ``capture.git`` author overrides (zero personal defaults)."""

    if config is None:
        return CaptureGitConfig()
    if not isinstance(config, Mapping):
        raise ValueError("vault config must be a mapping")
    capture = config.get("capture")
    if capture is None:
        return CaptureGitConfig()
    if not isinstance(capture, Mapping):
        raise ValueError("capture must be a mapping")
    git_cfg = capture.get("git")
    if git_cfg is None:
        return CaptureGitConfig()
    if not isinstance(git_cfg, Mapping):
        raise ValueError("capture.git must be a mapping")
    _check_mapping_keys(git_cfg, _CAPTURE_GIT_KEYS, "capture.git")

    author_name = _validate_clean_text(
        git_cfg.get("author_name"),
        field_name="capture.git.author_name",
        max_len=_MAX_AUTHOR_NAME_LEN,
    )
    if author_name is not None and ("<" in author_name or ">" in author_name):
        raise ValueError("capture.git.author_name must not contain angle brackets")

    author_email = _validate_clean_text(
        git_cfg.get("author_email"),
        field_name="capture.git.author_email",
        max_len=_MAX_AUTHOR_EMAIL_LEN,
    )
    if author_email is not None and not _EMAIL_RE.fullmatch(author_email):
        raise ValueError("capture.git.author_email must be a valid email address")

    return CaptureGitConfig(author_name=author_name, author_email=author_email)


def capture_git_env(config: CaptureGitConfig) -> dict[str, str]:
    """Build git author/committer environment overrides for configured fields only."""

    env: dict[str, str] = {}
    if config.author_name is not None:
        env["GIT_AUTHOR_NAME"] = config.author_name
        env["GIT_COMMITTER_NAME"] = config.author_name
    if config.author_email is not None:
        env["GIT_AUTHOR_EMAIL"] = config.author_email
        env["GIT_COMMITTER_EMAIL"] = config.author_email
    return env


def parse_local_ops_config(
    config: Mapping[str, Any] | None,
    *,
    root: Path,
    environ: Mapping[str, str] | None = None,
) -> LocalOpsConfig:
    """Parse all local-ops separation settings from ``vault.yaml`` and env."""

    return LocalOpsConfig(
        actor=resolve_actor(environ=environ),
        cache_dir=resolve_cache_dir(environ=environ, vault_root=root),
        status=parse_status_config(config, root=root),
        ontology=parse_ontology_config(config, root=root),
        capture_git=parse_capture_git_config(config),
    )


def _read_regular_json(path: Path, *, dir_fd: int | None = None) -> Mapping[str, Any] | None:
    raw = _read_regular_bytes(path, max_bytes=_MAX_PIPELINE_STATUS_BYTES, dir_fd=dir_fd)
    if raw is None:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None
    return parsed if isinstance(parsed, Mapping) else None


def _safe_stage_number(value: Any) -> bool:
    # Check the integer range before any float conversion.
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return -(2**63) <= value <= 2**63 - 1
    return isinstance(value, float) and math.isfinite(value)


def _sanitize_stage_summary(
    stage_name: str, payload: Mapping[str, Any]
) -> tuple[dict[str, Any], bool]:
    """Keep only safe summary scalars/codes from one pipeline stage ``status.json``."""

    summary: dict[str, Any] = {"stage": stage_name}
    # The stage already identifies itself through its configured directory.
    # Free-form kind, extension count keys and adapter error details stay local.
    invalid_status = False
    for key in ("status", "state", "result"):
        val = payload.get(key)
        if isinstance(val, str) and val in (_STAGE_STATES | _STAGE_FAILURES):
            summary[key] = val
        elif key in payload:
            invalid_status = True
            summary[key] = "unknown"
    for key in ("ok", "stale"):
        val = payload.get(key)
        if isinstance(val, bool):
            summary[key] = val
    invalid_number = False
    for key in ("exit_code", "lag_seconds"):
        if key in payload:
            val = payload[key]
            if _safe_stage_number(val):
                summary[key] = val
            else:
                invalid_number = True
    for key in ("updated_at", "finished_at", "published_at", "source_as_of"):
        val = payload.get(key)
        if isinstance(val, str) and _SAFE_TIME_RE.fullmatch(val):
            summary[key] = val
    # Support memfw-pipeline nested freshness block (docs/pipeline.md).
    freshness = payload.get("freshness")
    if isinstance(freshness, Mapping):
        f_stale = freshness.get("stale")
        if isinstance(f_stale, bool):
            summary["stale"] = summary.get("stale", False) or f_stale
        f_lag = freshness.get("lag_seconds")
        if "lag_seconds" not in summary and "lag_seconds" in freshness:
            if _safe_stage_number(f_lag):
                summary["lag_seconds"] = f_lag
            else:
                invalid_number = True
        f_as_of = freshness.get("source_as_of")
        if (
            "source_as_of" not in summary
            and isinstance(f_as_of, str)
            and _SAFE_TIME_RE.fullmatch(f_as_of)
        ):
            summary["source_as_of"] = f_as_of
    raw_counts = payload.get("counts")
    if isinstance(raw_counts, Mapping):
        safe_counts = {
            k: v
            for k, v in raw_counts.items()
            if k in _STAGE_COUNT_KEYS
            and isinstance(v, int)
            and not isinstance(v, bool)
            and 0 <= v <= 2**63 - 1
        }
        if safe_counts:
            summary["counts"] = safe_counts
    had_raw_errors = False
    for key in ("errors", "warnings"):
        raw_list = payload.get(key)
        if isinstance(raw_list, list):
            if key == "errors" and len(raw_list) > 0:
                had_raw_errors = True
            allowed = _STAGE_FAILURES if key == "errors" else _STAGE_WARNINGS
            fallback = "redacted_error" if key == "errors" else "redacted_warning"
            summary[key] = list(dict.fromkeys(
                item if isinstance(item, str) and item in allowed else fallback
                for item in raw_list[:16]
            ))
    if invalid_number:
        summary.setdefault("errors", []).append("invalid_number")

    status_lower = str(summary.get("status") or "").lower()
    state_lower = str(summary.get("state") or "").lower()
    result_lower = str(summary.get("result") or "").lower()
    unhealthy = (
        summary.get("ok") is False
        or summary.get("stale") is True
        or (isinstance(summary.get("exit_code"), (int, float)) and summary["exit_code"] != 0)
        or invalid_status
        or status_lower in (_UNHEALTHY_STATUSES | _STAGE_FAILURES)
        or state_lower in (_UNHEALTHY_STATUSES | _STAGE_FAILURES)
        or result_lower in (_UNHEALTHY_STATUSES | _STAGE_FAILURES | {"never_run"})
        or had_raw_errors
        or bool(summary.get("errors"))
    )
    return summary, unhealthy


def read_pipeline_state_summary(state_dir: Path) -> dict[str, Any]:
    """Read generic ``memfw-pipeline`` ``<state_dir>/<stage>/status.json`` summaries safely.

    Opens directories and ``status.json`` via ``dir_fd`` with ``O_NOFOLLOW`` and
    ``O_NONBLOCK`` to prevent symlink/TOCTOU/FIFO attacks. Never echoes paths.
    """

    base = Path(state_dir)
    if _has_non_os_symlink_component(base):
        return {
            "configured": True,
            "available": False,
            "error": "symlink_refused",
            "stage_count": 0,
            "stages": {},
            "unhealthy_stages": [],
        }

    dir_flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        base_fd = os.open(base, dir_flags)
    except OSError:
        return {
            "configured": True,
            "available": False,
            "error": "unreadable_state_dir",
            "stage_count": 0,
            "stages": {},
            "unhealthy_stages": [],
        }

    stages: dict[str, dict[str, Any]] = {}
    unhealthy: list[str] = []
    try:
        try:
            entries = sorted(os.scandir(base_fd), key=lambda entry: entry.name)
        except OSError:
            return {
                "configured": True,
                "available": False,
                "error": "unreadable_state_dir",
                "stage_count": 0,
                "stages": {},
                "unhealthy_stages": [],
            }

        for entry in entries:
            if len(stages) >= _MAX_PIPELINE_STAGES:
                break
            name = entry.name
            if (
                name.startswith(".")
                or entry.is_symlink()
                or not entry.is_dir(follow_symlinks=False)
                or not _STAGE_NAME_RE.fullmatch(name)
            ):
                continue
            try:
                stage_fd = os.open(name, dir_flags, dir_fd=base_fd)
            except OSError:
                continue
            try:
                try:
                    st_info = os.lstat("status.json", dir_fd=stage_fd)
                except FileNotFoundError:
                    continue
                except OSError:
                    stages[name] = {
                        "stage": name,
                        "ok": False,
                        "errors": ["unreadable_status"],
                    }
                    unhealthy.append(name)
                    continue
                if stat.S_ISLNK(st_info.st_mode):
                    stages[name] = {"stage": name, "ok": False, "errors": ["symlink_refused"]}
                    unhealthy.append(name)
                    continue
                parsed = _read_regular_json(Path("status.json"), dir_fd=stage_fd)
                if parsed is None:
                    stages[name] = {
                        "stage": name,
                        "ok": False,
                        "errors": ["unreadable_status"],
                    }
                    unhealthy.append(name)
                    continue
                summary, is_unhealthy = _sanitize_stage_summary(name, parsed)
                stages[name] = summary
                if is_unhealthy:
                    unhealthy.append(name)
            finally:
                os.close(stage_fd)
    finally:
        os.close(base_fd)

    return {
        "configured": True,
        "available": True,
        "stage_count": len(stages),
        "stages": stages,
        "unhealthy_stages": unhealthy,
    }


__all__ = [
    "ACTOR_ENV",
    "CACHE_DIR_ENV",
    "DEFAULT_BACKLOG_MIN_DAYS",
    "DEFAULT_STALE_AFTER_HOURS",
    "CaptureGitConfig",
    "LocalOpsConfig",
    "OntologyConfig",
    "StatusConfig",
    "capture_git_env",
    "parse_capture_git_config",
    "parse_local_ops_config",
    "parse_ontology_config",
    "parse_status_config",
    "read_pipeline_state_summary",
    "resolve_actor",
    "resolve_cache_dir",
    "resolve_concepts_dir",
]

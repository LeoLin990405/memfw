"""OKF v0.3 profile linter (``okf-profile-v1`` §1, §2, §8).

Reports NEVER include file content or host-absolute paths: every finding uses
only a bundle-relative POSIX id and a closed error/warning code.
"""

from __future__ import annotations

import fnmatch
import os
import stat
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from .profile import (
    BUNDLE_METADATA_FILES,
    CONFLICT_SUFFIX_ALIASES,
    MEMFW_CONCEPT_EXTENSION_KEYS,
    MEMFW_PREFIX,
    RESERVED_FILES,
    STATUS_NORMALIZATION_MAP,
    UNPREFIXED_TO_MEMFW,
    VALID_STATUSES,
    VALID_TYPES,
    canonical_compare_value,
    check_bundle_index,
    has_wikilinks_only,
    is_absent,
    is_valid_date_or_offset_datetime,
    normalize_tags_value,
    parse_bundle_manifest,
    parse_frontmatter,
    read_regular_file_nofollow,
    read_relative_file_nofollow,
    walk_bundle_nofollow,
)

_MODEL_INDICATOR_KEYS = frozenset({"generated_by", "model", "x-memfw-generated"})
_MODEL_SOURCE_PREFIXES = ("model:", "llm:", "deepseek:")


class OkfLintInputError(ValueError):
    """Raised when lint input is missing, unreadable, or fails symlink safety (exit 2)."""


@dataclass(frozen=True, slots=True)
class OkfLintFinding:
    file: str
    code: str

    def as_dict(self) -> dict[str, str]:
        return {"file": self.file, "code": self.code}


@dataclass(frozen=True, slots=True)
class OkfLintResult:
    ok: bool
    files_checked: int
    errors: list[OkfLintFinding] = field(default_factory=list)
    warnings: list[OkfLintFinding] = field(default_factory=list)

    @property
    def error_counts(self) -> dict[str, int]:
        return dict(sorted(Counter(item.code for item in self.errors).items()))

    @property
    def warning_counts(self) -> dict[str, int]:
        return dict(sorted(Counter(item.code for item in self.warnings).items()))

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "files_checked": self.files_checked,
            "errors": [item.as_dict() for item in self.errors],
            "warnings": [item.as_dict() for item in self.warnings],
            "error_counts": self.error_counts,
            "warning_counts": self.warning_counts,
        }


def _safe_os_reason(exc: OSError) -> str:
    """Return a sanitized OS error reason without leaking host absolute paths."""
    return exc.strerror or type(exc).__name__


def _extract_ignore_patterns(index_bytes: bytes | None) -> list[str]:
    if index_bytes is None:
        return []
    try:
        text = index_bytes.decode("utf-8")
    except UnicodeDecodeError:
        return []
    front, _, err = parse_frontmatter(text)
    if err is not None or not isinstance(front, dict):
        return []
    raw = front.get("x-memfw-lint-ignore")
    if is_absent(raw):
        return []
    if isinstance(raw, str):
        return [raw.strip()] if raw.strip() else []
    if isinstance(raw, list):
        return [item.strip() for item in raw if isinstance(item, str) and item.strip()]
    return []


def _is_ignored(rel: str, patterns: Sequence[str]) -> bool:
    for pattern in patterns:
        pat = pattern.strip()
        while pat.startswith("./"):
            pat = pat[2:]
        pat = pat.lstrip("/")
        if not pat:
            continue
        if pat.endswith("/"):
            prefix = pat.rstrip("/")
            if rel == prefix or rel.startswith(prefix + "/"):
                return True
            continue
        if rel == pat or fnmatch.fnmatch(rel, pat):
            return True
    return False


def _is_dot_path(rel: str) -> bool:
    return any(part.startswith(".") for part in PurePosixPath(rel).parts)


def _is_reserved_or_metadata(rel: str) -> bool:
    if _is_dot_path(rel):
        return True
    name = PurePosixPath(rel).name
    if name in RESERVED_FILES:
        return True
    return rel in BUNDLE_METADATA_FILES


def _has_model_attribution_hint(front: dict[str, Any]) -> bool:
    for key in _MODEL_INDICATOR_KEYS:
        if key in front and not is_absent(front[key]):
            return True
    raw_source = front.get("source")
    if isinstance(raw_source, str):
        if raw_source.strip().lower().startswith(_MODEL_SOURCE_PREFIXES):
            return True
    return False


def _status_in_map(status_str: str) -> bool:
    return status_str in STATUS_NORMALIZATION_MAP or status_str.lower() in STATUS_NORMALIZATION_MAP


def lint_concept_text(
    rel: str,
    text: str,
) -> tuple[list[OkfLintFinding], list[OkfLintFinding]]:
    """Lint one Markdown concept's text and return ``(errors, warnings)`` (no content echoed)."""
    errors: list[OkfLintFinding] = []
    warnings: list[OkfLintFinding] = []

    def _err(code: str) -> None:
        errors.append(OkfLintFinding(file=rel, code=code))

    def _warn(code: str) -> None:
        warnings.append(OkfLintFinding(file=rel, code=code))

    front, body, parse_err = parse_frontmatter(text)
    if parse_err is not None or front is None:
        _err("okf_no_frontmatter")
        return errors, warnings

    # 1. Reserved x-memfw-* prefix check (§2.2, §2.3, §8)
    for key in sorted(front, key=str):
        key_str = str(key)
        if key_str.startswith(MEMFW_PREFIX) and key_str not in MEMFW_CONCEPT_EXTENSION_KEYS:
            _err(f"okf_reserved_prefix:{key_str}")

    # 2. Required OKF keys (§2.1, §3, §4, §8)
    raw_type = front.get("type")
    if is_absent(raw_type):
        _err("okf_no_type")
    elif not isinstance(raw_type, str) or raw_type.strip() not in VALID_TYPES:
        _err("okf_type_unknown")

    raw_title = front.get("title")
    if is_absent(raw_title) or not isinstance(raw_title, str):
        _err("okf_title_missing")

    raw_desc = front.get("description")
    if is_absent(raw_desc) or not isinstance(raw_desc, str):
        _err("okf_description_missing")

    raw_status = front.get("status")
    status_str = raw_status.strip() if isinstance(raw_status, str) else None
    if is_absent(raw_status) or status_str is None:
        _err("okf_status_invalid")
    elif status_str not in VALID_STATUSES:
        _err("okf_status_invalid")
        if not _status_in_map(status_str):
            _warn("okf_status_unmapped")
    else:
        raw_orig = front.get("x-memfw-status-original")
        if (
            isinstance(raw_orig, str)
            and raw_orig.strip()
            and not _status_in_map(raw_orig.strip())
        ):
            _warn("okf_status_unmapped")

    # 3. Key conflicts & unprefixed memfw key warnings (§2.2, §8)
    for alias in sorted(UNPREFIXED_TO_MEMFW):
        if alias in front and (
            alias in ("privacy", "sensitivity") or not is_absent(front[alias])
        ):
            _warn(f"okf_unprefixed_memfw_key:{alias}")

    for suffix, aliases in sorted(CONFLICT_SUFFIX_ALIASES.items()):
        prefixed_key = f"{MEMFW_PREFIX}{suffix}"
        if suffix in ("privacy", "sensitivity"):
            has_blank_classified = (
                (prefixed_key in front and is_absent(front[prefixed_key]))
                or any(alias in front and is_absent(front[alias]) for alias in aliases)
            )
            if has_blank_classified:
                _err(f"okf_key_conflict:{suffix}")
                continue
        present_values: list[tuple[str, Any]] = []
        if prefixed_key in front and not is_absent(front[prefixed_key]):
            present_values.append(canonical_compare_value(front[prefixed_key]))
        for alias in aliases:
            if alias in front and not is_absent(front[alias]):
                present_values.append(canonical_compare_value(front[alias]))
        if len(present_values) > 1 and any(v != present_values[0] for v in present_values[1:]):
            _err(f"okf_key_conflict:{suffix}")

    # 4. Datetime with offset checks (§2.2, §6, §8)
    for dt_key in (
        "x-memfw-created",
        "x-memfw-updated",
        "created",
        "created_at",
        "updated",
        "updated_at",
        "modified_at",
    ):
        if dt_key in front and not is_absent(front[dt_key]):
            if not is_valid_date_or_offset_datetime(front[dt_key]):
                _err(f"okf_datetime_no_offset:{dt_key}")

    # 5. Model-written generated block checks (§2.1, §6, §8)
    # Empty values / nulls / empty dicts count as absent (§2.1).
    has_non_absent_generated = "generated" in front and not is_absent(front["generated"])
    if has_non_absent_generated:
        gen = front["generated"]
        if (
            not isinstance(gen, dict)
            or is_absent(gen.get("by"))
            or not isinstance(gen.get("by"), str)
            or is_absent(gen.get("at"))
        ):
            _err("okf_generated_missing")
        elif not is_valid_date_or_offset_datetime(gen.get("at")):
            _err("okf_datetime_no_offset:generated.at")
    elif _has_model_attribution_hint(front):
        _err("okf_generated_missing")

    raw_verified = front.get("verified")
    if isinstance(raw_verified, list):
        for entry in raw_verified:
            if isinstance(entry, dict) and not is_absent(entry.get("at")):
                if not is_valid_date_or_offset_datetime(entry.get("at")):
                    _err("okf_datetime_no_offset:verified.at")
                    break

    # 6. Warnings (§2.1, §3, §4, §5, §8)
    if not normalize_tags_value(front.get("tags")):
        _warn("okf_tags_missing")

    is_wrapper = isinstance(raw_type, str) and raw_type.strip() == "wrapper"
    if (status_str == "deprecated" or is_wrapper) and is_absent(front.get("superseded_by")):
        _warn("okf_superseded_by_missing")

    if has_wikilinks_only(body):
        _warn("okf_wikilink_only")

    return errors, warnings


def _relative_under_bundle_root(item_path: Path, resolved_root: Path) -> Path:
    """Compute ``item_path``'s unresolved path relative to ``resolved_root``.

    Never calls ``resolve()`` on ``item_path`` or any component inside the bundle,
    so in-bundle symlinks (and symlinks outside pointing in) cannot bypass
    ``read_relative_file_nofollow``. Allows OS-level ancestor symlinks above
    ``bundle_root`` (e.g. macOS ``/tmp`` -> ``/private/tmp``), while strictly
    rejecting ``..`` or ``.`` components inside the bundle.
    """
    item_abs = item_path if item_path.is_absolute() else (Path.cwd() / item_path)
    rel: Path | None = None
    try:
        rel = item_abs.relative_to(resolved_root)
    except ValueError:
        for ancestor in reversed(item_abs.parents):
            try:
                anc_st = os.lstat(ancestor)
            except OSError:
                continue
            if stat.S_ISLNK(anc_st.st_mode) or not stat.S_ISDIR(anc_st.st_mode):
                continue
            try:
                if ancestor.resolve(strict=True) == resolved_root:
                    rel = item_abs.relative_to(ancestor)
                    break
            except OSError:
                continue
    if rel is None or not rel.parts or any(part in ("", ".", "..") for part in rel.parts):
        raise OkfLintInputError("file is outside bundle root")
    return rel


def lint_okf(
    target: Path | str | Sequence[Path | str],
    *,
    bundle_root: Path | str | None = None,
) -> OkfLintResult:
    """Lint an OKF v0.3 bundle directory or explicit list of files (§8).

    Raises :class:`OkfLintInputError` (CLI exit 2) on missing/unreadable inputs
    or symlink escapes. Never leaks host absolute paths or file contents.
    """
    if isinstance(target, (Path, str)):
        targets: list[Path] = [Path(target)]
    else:
        targets = [Path(item) for item in target]
    if not targets:
        raise OkfLintInputError("at least one bundle or file path is required")

    errors: list[OkfLintFinding] = []
    warnings: list[OkfLintFinding] = []
    files_checked = 0

    if len(targets) == 1:
        try:
            st0 = os.lstat(targets[0])
        except OSError as exc:
            raise OkfLintInputError(f"cannot read input: {_safe_os_reason(exc)}") from exc
        if stat.S_ISLNK(st0.st_mode):
            raise OkfLintInputError("refusing symlink input")
        if stat.S_ISDIR(st0.st_mode):
            try:
                snapshot = walk_bundle_nofollow(targets[0])
            except OSError as exc:
                raise OkfLintInputError(f"cannot read bundle: {_safe_os_reason(exc)}") from exc
            except ValueError as exc:
                raise OkfLintInputError(f"cannot read bundle: {exc}") from exc
            index_bytes = snapshot.get("index.md")
            try:
                manifest = parse_bundle_manifest(snapshot.get("manifest.json"))
            except (ValueError, RecursionError):
                errors.append(OkfLintFinding(file="manifest.json", code="okf_invalid_manifest"))
                manifest = {}
            index_check = check_bundle_index(index_bytes, manifest.get("okf_version"))
            errors.extend(
                OkfLintFinding(file="index.md", code=issue)
                for issue in index_check.issues
            )
            ignore_patterns = _extract_ignore_patterns(index_bytes)
            for rel, data in sorted(snapshot.items()):
                if _is_reserved_or_metadata(rel) or _is_ignored(rel, ignore_patterns):
                    continue
                files_checked += 1
                if not rel.endswith(".md"):
                    errors.append(OkfLintFinding(file=rel, code="okf_no_frontmatter"))
                    continue
                try:
                    text = data.decode("utf-8")
                except UnicodeDecodeError:
                    errors.append(OkfLintFinding(file=rel, code="okf_no_frontmatter"))
                    continue
                file_errors, file_warnings = lint_concept_text(rel, text)
                errors.extend(file_errors)
                warnings.extend(file_warnings)
            return OkfLintResult(
                ok=not errors,
                files_checked=files_checked,
                errors=errors,
                warnings=warnings,
            )

    # File list mode
    resolved_root: Path | None = None
    ignore_patterns_list: list[str] = []
    if bundle_root is not None:
        root_p = Path(bundle_root)
        try:
            root_st = os.lstat(root_p)
        except OSError as exc:
            raise OkfLintInputError(f"cannot read bundle root: {_safe_os_reason(exc)}") from exc
        if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
            raise OkfLintInputError("bundle root must be an existing non-symlink directory")
        try:
            resolved_root = root_p.resolve(strict=True)
        except OSError as exc:
            raise OkfLintInputError(f"cannot resolve bundle root: {_safe_os_reason(exc)}") from exc
        try:
            index_bytes = read_relative_file_nofollow(resolved_root, "index.md")
            ignore_patterns_list = _extract_ignore_patterns(index_bytes)
        except (OSError, ValueError):
            ignore_patterns_list = []

    for item_path in targets:
        if resolved_root is not None:
            # Resolve boundary BEFORE opening any file without resolving item_path itself,
            # then walk every relative component with O_NOFOLLOW before applying skip rules.
            rel_candidate = _relative_under_bundle_root(item_path, resolved_root)
            rel = rel_candidate.as_posix()
            try:
                data = read_relative_file_nofollow(resolved_root, rel)
            except OSError as exc:
                raise OkfLintInputError(f"cannot read input: {_safe_os_reason(exc)}") from exc
            except ValueError as exc:
                raise OkfLintInputError(f"cannot read input: {exc}") from exc
            if _is_reserved_or_metadata(rel) or _is_ignored(rel, ignore_patterns_list):
                continue
        else:
            try:
                st = os.lstat(item_path)
            except OSError as exc:
                raise OkfLintInputError(f"cannot read input: {_safe_os_reason(exc)}") from exc
            if stat.S_ISLNK(st.st_mode):
                raise OkfLintInputError("refusing symlink input")
            if stat.S_ISDIR(st.st_mode):
                raise OkfLintInputError("pass either a single bundle directory or a list of files")
            rel = item_path.name
            if _is_reserved_or_metadata(rel):
                continue
            try:
                data = read_regular_file_nofollow(item_path)
            except OSError as exc:
                raise OkfLintInputError(f"cannot read input: {_safe_os_reason(exc)}") from exc
            except ValueError as exc:
                raise OkfLintInputError(f"cannot read input: {exc}") from exc

        files_checked += 1
        if not rel.endswith(".md"):
            errors.append(OkfLintFinding(file=rel, code="okf_no_frontmatter"))
            continue
        try:
            text = data.decode("utf-8")
        except UnicodeDecodeError:
            errors.append(OkfLintFinding(file=rel, code="okf_no_frontmatter"))
            continue
        file_errors, file_warnings = lint_concept_text(rel, text)
        errors.extend(file_errors)
        warnings.extend(file_warnings)

    return OkfLintResult(
        ok=not errors,
        files_checked=files_checked,
        errors=errors,
        warnings=warnings,
    )


__all__ = [
    "OkfLintFinding",
    "OkfLintInputError",
    "OkfLintResult",
    "lint_concept_text",
    "lint_okf",
]

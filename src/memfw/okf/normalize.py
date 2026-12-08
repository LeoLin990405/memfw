"""OKF v0.3 profile normalizer (``okf-profile-v1`` §2, §3, §4, §6).

Safety invariant: **original files are NEVER overwritten in place.** The
normalizer checks case-insensitive / symlink-safe overlap, stages all outputs
into a fresh temporary directory via ``O_NOFOLLOW | O_CREAT | O_EXCL``, and
atomically publishes to a distinct new output directory plus a reversible
unified diff (``normalize.diff``).
"""

from __future__ import annotations

import difflib
import json
import os
import shutil
import stat
import tempfile
from collections import Counter
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from .export import _validate_bundle_snapshot
from .profile import (
    BUNDLE_METADATA_FILES,
    CONFLICT_SUFFIX_ALIASES,
    MAX_BUNDLE_ENTRIES,
    MAX_BUNDLE_FILE_BYTES,
    MEMFW_CONCEPT_EXTENSION_KEYS,
    MEMFW_PREFIX,
    OKF_V03_VERSION,
    RESERVED_FILES,
    STATUS_NORMALIZATION_MAP,
    TYPE_NORMALIZATION_MAP,
    UNPREFIXED_TO_MEMFW,
    VALID_STATUSES,
    VALID_TYPES,
    canonical_compare_value,
    check_bundle_index,
    is_absent,
    normalize_tags_value,
    parse_bundle_manifest,
    parse_frontmatter,
    read_regular_file_nofollow,
    walk_bundle_nofollow,
)


@dataclass(frozen=True, slots=True)
class OkfNormalizeItem:
    file: str
    changed: bool
    type_after: str
    status_after: str
    unmapped_status: bool
    diff: str
    output_file: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "file": self.file,
            "changed": self.changed,
            "type": self.type_after,
            "status": self.status_after,
            "unmapped_status": self.unmapped_status,
            "output_file": self.output_file,
        }


@dataclass(frozen=True, slots=True)
class OkfNormalizeResult:
    dry_run: bool
    output_dir: Path | None
    diff_path: Path | None
    items: list[OkfNormalizeItem] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    unified_diff: str = ""
    warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.errors

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "dry_run": self.dry_run,
            "file_count": len(self.items),
            "changed_count": sum(1 for item in self.items if item.changed),
            "unmapped_status_count": sum(1 for item in self.items if item.unmapped_status),
            "output_dir": str(self.output_dir) if self.output_dir is not None else None,
            "diff_path": str(self.diff_path) if self.diff_path is not None else None,
            "items": [item.as_dict() for item in self.items],
            "errors": list(self.errors),
            **({"warnings": list(self.warnings)} if self.warnings else {}),
        }


def _same_file(left: Path, right: Path) -> bool:
    try:
        return os.path.samefile(left, right)
    except OSError:
        return False


def _is_within_case_safe(path: Path, parent: Path) -> bool:
    """True if ``path`` is ``parent`` or inside it (handles case-insensitive FS)."""
    p_res = path.expanduser().resolve()
    par_res = parent.expanduser().resolve()
    if par_res.exists():
        for cand in (p_res, *p_res.parents):
            if cand.exists() and _same_file(cand, par_res):
                return True
    par_folded = str(par_res).casefold()
    return any(str(cand).casefold() == par_folded for cand in (p_res, *p_res.parents))


def _same_or_overlapping(src: Path, dst: Path) -> bool:
    """Return True if ``dst`` could overwrite, contain, or lie inside ``src``."""
    if _is_within_case_safe(src, dst) or _is_within_case_safe(dst, src):
        return True
    # Single-file source: also refuse outputting directly into the source's parent directory,
    # where ``out / src.name`` would overwrite the original file!
    if src.is_file() and _is_within_case_safe(src.parent, dst) and _is_within_case_safe(
        dst, src.parent
    ):
        return True
    return False


def _render_frontmatter_and_body(front: dict[str, Any], body: str, original_text: str) -> str:
    eol = "\r\n" if "\r\n" in original_text else "\n"
    header = yaml.safe_dump(front, sort_keys=False, allow_unicode=True, width=100).strip()
    if eol != "\n":
        header = header.replace("\n", eol)
    # Preserve body exactly after frontmatter delimiter (do not strip trailing spaces or EOL).
    if body:
        body_clean = body.lstrip("\r\n")
        if body_clean:
            return f"---{eol}{header}{eol}---{eol}{eol}{body_clean}"
    if original_text.endswith(("\n", "\r")):
        return f"---{eol}{header}{eol}---{eol}"
    return f"---{eol}{header}{eol}---"


def _make_reversible_unified_diff(rel: str, old_text: str | None, new_text: str) -> str:
    """Emit a POSIX/GNU-patch-compatible unified diff (handles missing final newline)."""
    raw_lines = list(
        difflib.unified_diff(
            (old_text or "").splitlines(keepends=True),
            new_text.splitlines(keepends=True),
            fromfile=f"a/{rel}" if old_text is not None else "/dev/null",
            tofile=f"b/{rel}",
        )
    )
    out: list[str] = []
    for line in raw_lines:
        if line.endswith("\n"):
            out.append(line)
        else:
            out.append(line + "\n\\ No newline at end of file\n")
    return "".join(out)


def _write_new_file_nofollow(path: Path, data: bytes) -> None:
    """Write bytes to a brand-new file using ``O_NOFOLLOW | O_CREAT | O_EXCL``."""
    flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
    )
    with os.fdopen(os.open(path, flags, 0o644), "wb") as output:
        output.write(data)


def _normalize_root_index(text: str | None, bundle_name: str) -> str:
    front, body, error = parse_frontmatter(text or "")
    if error is not None:
        raise ValueError("okf_invalid_index")
    if text is not None and front is not None and front.get("okf_version") == OKF_V03_VERSION:
        if not check_bundle_index(text.encode("utf-8")).issues:
            return text

    front = front or {}
    front["okf_version"] = OKF_V03_VERSION
    if not isinstance(front.get("title"), str) or not front["title"].strip():
        front["title"] = bundle_name.strip() or "OKF bundle"
    if not isinstance(front.get("description"), str) or not front["description"].strip():
        front["description"] = "OKF migration draft."
    if not isinstance(front.get("license"), str) or not front["license"].strip():
        front.pop("license", None)

    eol = "\r\n" if text and "\r\n" in text else "\n"
    header = yaml.safe_dump(front, sort_keys=False, allow_unicode=True, width=100).strip()
    header = header.replace("\n", eol)
    if text is None:
        body = f"{eol}# {front['title']}{eol}"
    return f"---{eol}{header}{eol}---{eol}{body}"


def _validate_draft(files: dict[str, bytes]) -> list[str]:
    """Apply directory validation to the exact files prepared for publication."""
    parents = {
        parent.as_posix()
        for rel in files
        for parent in PurePosixPath(rel).parents
        if parent.parts
    }
    if parents.intersection(files):
        return ["okf_draft_path_conflict"]
    if len(files) + len(parents) > MAX_BUNDLE_ENTRIES:
        return ["okf_draft_too_many_entries"]
    errors = [
        f"{rel}: okf_draft_file_too_large"
        for rel, data in sorted(files.items()) if len(data) > MAX_BUNDLE_FILE_BYTES
    ]
    if errors:
        return errors
    validation, _ = _validate_bundle_snapshot(files, require_index=True)
    return [] if validation.valid else ["okf_invalid_migration_draft"]


def normalize_concept_text(
    rel: str,
    text: str,
) -> tuple[str | None, OkfNormalizeItem | None, list[str]]:
    """Normalize one Markdown concept in memory.

    Returns ``(new_text, item, errors)``. On any contract violation (reserved
    ``x-memfw-*`` key, key conflict, missing/invalid frontmatter), returns
    ``(None, None, errors)`` without mutating anything.
    """
    front, body, parse_err = parse_frontmatter(text)
    if parse_err is not None or front is None:
        return None, None, [f"{rel}: okf_no_frontmatter"]

    errors: list[str] = []
    for key in sorted(front, key=str):
        key_str = str(key)
        if key_str.startswith(MEMFW_PREFIX) and key_str not in MEMFW_CONCEPT_EXTENSION_KEYS:
            errors.append(f"{rel}: okf_reserved_prefix:{key_str}")

    for suffix, aliases in sorted(CONFLICT_SUFFIX_ALIASES.items()):
        prefixed_key = f"{MEMFW_PREFIX}{suffix}"
        if suffix in ("privacy", "sensitivity"):
            has_blank_classified = (
                (prefixed_key in front and is_absent(front[prefixed_key]))
                or any(alias in front and is_absent(front[alias]) for alias in aliases)
            )
            if has_blank_classified:
                errors.append(f"{rel}: okf_key_conflict:{suffix}")
                continue
        present_values: list[tuple[str, Any]] = []
        if prefixed_key in front and not is_absent(front[prefixed_key]):
            present_values.append(canonical_compare_value(front[prefixed_key]))
        for alias in aliases:
            if alias in front and not is_absent(front[alias]):
                present_values.append(canonical_compare_value(front[alias]))
        if len(present_values) > 1 and any(v != present_values[0] for v in present_values[1:]):
            errors.append(f"{rel}: okf_key_conflict:{suffix}")

    if errors:
        return None, None, errors

    # Build normalized frontmatter dict: drop empty-as-absent, prefix §2.2 keys,
    # preserve §2.3 domain keys verbatim.
    normalized: dict[str, Any] = {}
    domain_keys: dict[str, Any] = {}
    memfw_keys: dict[str, Any] = {}

    for raw_key, raw_val in front.items():
        key = str(raw_key)
        if is_absent(raw_val) and key not in (
            "privacy",
            "x-memfw-privacy",
            "sensitivity",
            "x-memfw-sensitivity",
        ):
            continue
        if key in UNPREFIXED_TO_MEMFW:
            prefixed_key, _ = UNPREFIXED_TO_MEMFW[key]
            memfw_keys.setdefault(prefixed_key, raw_val)
        elif key in MEMFW_CONCEPT_EXTENSION_KEYS:
            memfw_keys[key] = raw_val
        elif key in (
            "type",
            "title",
            "description",
            "tags",
            "status",
            "superseded_by",
            "sources",
            "generated",
            "verified",
            "resource",
            "stale_after",
        ):
            normalized[key] = raw_val
        else:
            domain_keys[key] = raw_val

    # Tags normalization (§2.1: scalar -> one-item list)
    if "tags" in normalized:
        tags_list = normalize_tags_value(normalized["tags"])
        if tags_list:
            normalized["tags"] = tags_list
        else:
            normalized.pop("tags", None)

    # Type normalization (§3)
    raw_type_val = normalized.get("type")
    raw_type_str = raw_type_val.strip() if isinstance(raw_type_val, str) else ""
    forced_status: str | None = None

    if not raw_type_str:
        # §3: lesson (incl. memory_type: lesson)
        mem_type = domain_keys.get("memory_type")
        if isinstance(mem_type, str) and mem_type.strip().lower() == "lesson":
            final_type = "lesson"
            domain_keys.pop("memory_type", None)
        else:
            final_type = "unclassified"
            forced_status = "draft"
    elif raw_type_str.lower() == "canonical":
        # §3: canonical used as a type -> not a type; set status: stable, type: unclassified
        final_type = "unclassified"
        forced_status = "stable"
    elif raw_type_str in TYPE_NORMALIZATION_MAP:
        final_type, extra_fields = TYPE_NORMALIZATION_MAP[raw_type_str]
        for ek, ev in extra_fields.items():
            if ek == "status":
                forced_status = ev
            elif ek.startswith(MEMFW_PREFIX):
                memfw_keys.setdefault(ek, ev)
    elif raw_type_str in VALID_TYPES:
        final_type = raw_type_str
    else:
        final_type = "unclassified"
        forced_status = "draft"

    normalized["type"] = final_type

    # Status normalization (§4) + §3 forced status overrides
    unmapped_status = False
    raw_status_val = normalized.get("status")
    raw_status_str = raw_status_val.strip() if isinstance(raw_status_val, str) else ""

    if raw_status_str:
        mapped = STATUS_NORMALIZATION_MAP.get(raw_status_str)
        if mapped is None:
            mapped = STATUS_NORMALIZATION_MAP.get(raw_status_str.lower())
        if mapped is not None:
            final_status, progress_val = mapped
            if progress_val is not None:
                memfw_keys.setdefault("x-memfw-progress", progress_val)
        else:
            final_status = "draft"
            unmapped_status = True
        if forced_status is not None:
            final_status = forced_status
        if raw_status_val != final_status or raw_status_str not in VALID_STATUSES:
            memfw_keys.setdefault("x-memfw-status-original", raw_status_val)
    else:
        final_status = forced_status or "draft"

    normalized["status"] = final_status

    # Assemble deterministic field order: OKF standard keys -> x-memfw-* -> domain keys
    ordered: dict[str, Any] = {}
    for k in (
        "type",
        "title",
        "description",
        "tags",
        "status",
        "superseded_by",
        "sources",
        "generated",
        "verified",
        "resource",
        "stale_after",
    ):
        if k in normalized:
            ordered[k] = normalized[k]
    for k in (
        "x-memfw-class",
        "x-memfw-privacy",
        "x-memfw-sensitivity",
        "x-memfw-tenant",
        "x-memfw-scope",
        "x-memfw-created",
        "x-memfw-updated",
        "x-memfw-status-original",
        "x-memfw-progress",
        "x-memfw-id",
    ):
        if k in memfw_keys:
            ordered[k] = memfw_keys[k]
    for k, v in domain_keys.items():
        ordered[k] = v

    rendered = _render_frontmatter_and_body(ordered, body, text)
    diff_text = _make_reversible_unified_diff(rel, text, rendered)
    item = OkfNormalizeItem(
        file=rel,
        changed=(rendered != text),
        type_after=final_type,
        status_after=final_status,
        unmapped_status=unmapped_status,
        diff=diff_text,
    )
    return rendered, item, []


def normalize_okf(
    source: Path | str,
    *,
    output: Path | str | None = None,
    dry_run: bool = False,
) -> OkfNormalizeResult:
    """Prepare a v0.3 migration draft from a concept, an index, or a bundle directory.

    **Never overwrites ``source`` in place.** Refuses any overlapping path
    (including case-insensitive macOS aliases), refuses symlinked or non-empty
    existing output paths, and stages atomically in a scratch directory before
    publishing to ``output``.
    """
    src_path = Path(source)
    try:
        src_st = os.lstat(src_path)
    except OSError as exc:
        raise ValueError(f"source is unreadable: {exc.strerror or type(exc).__name__}") from exc
    if stat.S_ISLNK(src_st.st_mode):
        raise ValueError("refusing symlink source")

    src_resolved = src_path.expanduser().resolve(strict=True)

    out_path: Path | None = None
    if output is not None:
        out_path = Path(output)
        if out_path.is_symlink():
            raise ValueError("refusing symlink output path")
        if _same_or_overlapping(src_resolved, out_path):
            raise ValueError(
                "refusing to write normalized output onto or overlapping the original source"
            )
        if out_path.exists():
            if not out_path.is_dir():
                raise ValueError("output path already exists and is not an empty directory")
            if any(out_path.iterdir()):
                raise ValueError("refusing to write into non-empty output directory")
    elif not dry_run:
        if stat.S_ISDIR(src_st.st_mode):
            out_path = src_resolved.with_name(f"{src_resolved.name}.normalized")
        else:
            out_path = src_resolved.parent / f"{src_resolved.stem}.normalized"
        if out_path.exists() or out_path.is_symlink():
            raise ValueError(
                f"default sibling output already exists: {out_path.name}; pass explicit --out"
            )

    source_is_bundle = stat.S_ISDIR(src_st.st_mode)
    if source_is_bundle:
        file_entries = walk_bundle_nofollow(src_resolved)
    else:
        name = src_resolved.name
        source_error = None
        if name != "index.md" and name.casefold() in RESERVED_FILES | BUNDLE_METADATA_FILES:
            source_error = "okf_reserved_source"
        elif name.startswith(".") or not name.endswith(".md"):
            source_error = "okf_not_concept_source"
        if source_error is not None:
            return OkfNormalizeResult(
                dry_run=dry_run, output_dir=None, diff_path=None, errors=[f"{name}: {source_error}"]
            )
        file_entries = {name: read_regular_file_nofollow(src_resolved)}

    planned_outputs: list[tuple[str, str, OkfNormalizeItem]] = []
    errors: list[str] = []
    warnings: list[str] = []
    for rel, raw_bytes in sorted(file_entries.items()):
        name = Path(rel).name
        if not rel.endswith(".md") or name in RESERVED_FILES:
            continue
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            errors.append(f"{rel}: not valid UTF-8")
            continue
        rendered, item, item_errors = normalize_concept_text(rel, text)
        if item_errors or rendered is None or item is None:
            errors.extend(item_errors)
            continue
        planned_outputs.append((rel, rendered, item))

    draft_files = {rel: rendered.encode("utf-8") for rel, rendered, _ in planned_outputs}
    diffs = [item.diff for _, _, item in planned_outputs if item.diff]
    if source_is_bundle:
        # Preserve navigation and attached files at the same relative paths.
        draft_files = {**file_entries, **draft_files}
        draft_files.pop("normalize.diff", None)

    raw_manifest = file_entries.get("manifest.json")
    manifest: dict[str, Any] = {}
    try:
        manifest = parse_bundle_manifest(raw_manifest)
    except (ValueError, RecursionError):
        errors.append("manifest.json: okf_invalid_manifest")

    raw_index = file_entries.get("index.md")
    if source_is_bundle or raw_index is not None:
        index_check = check_bundle_index(raw_index, manifest.get("okf_version"))
        warnings.extend(f"index.md: {issue}" for issue in index_check.issues)
    bundle_name = src_resolved.name if source_is_bundle else src_resolved.stem
    if not source_is_bundle and raw_index is not None:
        bundle_name = src_resolved.parent.name
    try:
        old_index = raw_index.decode("utf-8") if raw_index is not None else None
        new_index = _normalize_root_index(old_index, bundle_name)
    except ValueError:
        errors.append("index.md: okf_invalid_index")
    else:
        draft_files["index.md"] = new_index.encode("utf-8")
        diffs.append(_make_reversible_unified_diff("index.md", old_index, new_index))

    if raw_manifest is not None and not errors:
        manifest["okf_version"] = OKF_V03_VERSION
        manifest["concept_count"] = len(planned_outputs)
        if "type_counts" in manifest:
            manifest["type_counts"] = dict(
                Counter(item.type_after for _, _, item in planned_outputs)
            )
        for key in ("valid", "invalid_count", "errors", "warnings", "wikilinks"):
            manifest.pop(key, None)
        old_manifest = raw_manifest.decode("utf-8")
        new_manifest = json.dumps(manifest, ensure_ascii=True, indent=2) + "\n"
        draft_files["manifest.json"] = new_manifest.encode("utf-8")
        diffs.append(_make_reversible_unified_diff("manifest.json", old_manifest, new_manifest))

    combined_diff = "".join(diffs)
    draft_files["normalize.diff"] = combined_diff.encode("utf-8")
    if not errors:
        errors.extend(_validate_draft(draft_files))

    if dry_run or out_path is None or errors:
        return OkfNormalizeResult(
            dry_run=dry_run or out_path is None,
            output_dir=None if (dry_run or errors) else out_path,
            diff_path=None,
            items=[item for _, _, item in planned_outputs],
            errors=errors,
            unified_diff="" if errors else combined_diff,
            warnings=warnings,
        )

    out_resolved = out_path.expanduser().resolve()
    out_resolved.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(tempfile.mkdtemp(prefix=f".{out_resolved.name}.tmp-", dir=out_resolved.parent))
    try:
        for rel, data in draft_files.items():
            target_file = stage_dir / rel
            target_file.parent.mkdir(parents=True, exist_ok=True)
            _write_new_file_nofollow(target_file, data)
        # Re-check overlap and publish atomically.
        if _same_or_overlapping(src_resolved, out_resolved):
            raise ValueError("refusing overlapping output path")
        if out_resolved.exists():
            if not out_resolved.is_dir() or any(out_resolved.iterdir()):
                raise ValueError("output path became non-empty before publish")
            out_resolved.rmdir()
        stage_dir.rename(out_resolved)
    except Exception:
        shutil.rmtree(stage_dir, ignore_errors=True)
        raise

    diff_file = out_path / "normalize.diff"
    return OkfNormalizeResult(
        dry_run=False,
        output_dir=out_path,
        diff_path=diff_file,
        items=[replace(item, output_file=rel) for rel, _, item in planned_outputs],
        errors=[],
        unified_diff=combined_diff,
        warnings=warnings,
    )


__all__ = [
    "OkfNormalizeItem",
    "OkfNormalizeResult",
    "normalize_concept_text",
    "normalize_okf",
]

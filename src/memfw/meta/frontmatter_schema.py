"""JSON Schema (Draft 2020-12) frontmatter validation and pre-commit integration.

Validates YAML frontmatter for both vault Markdown notes and ``meta/`` rule
files against packaged JSON Schemas using:

1. ``check-jsonschema`` CLI (when configured or discovered on ``PATH``),
2. ``jsonschema`` Python package fallback (when installed), or
3. a deterministic built-in Draft 2020-12 core subset validator.

Explicit ``backend="check-jsonschema"`` and ``pre_commit_enabled=True`` fail
closed with blocking ``CheckFinding(severity="error")`` results when the
required binary, configuration, or subprocess check fails or times out.
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from importlib import resources
from pathlib import Path
from typing import Any, Final, Literal

import yaml

try:
    import jsonschema as _jsonschema  # type: ignore[import-untyped]
except ImportError:  # pragma: no cover - optional runtime dependency
    _jsonschema = None

SchemaBackend = Literal["auto", "check-jsonschema", "jsonschema", "builtin"]
FrontmatterKind = Literal["vault_note", "meta_rule"]

ALLOWED_SCHEMA_BACKENDS: Final[tuple[SchemaBackend, ...]] = (
    "auto",
    "check-jsonschema",
    "jsonschema",
    "builtin",
)
META_RULE_SCHEMA: Final[str] = "memfw-meta-rule/1"
ZERO_OID: Final[str] = "0" * 40

VAULT_NOTE_SCHEMA_NAME: Final[str] = "vault_note_frontmatter.schema.json"
META_RULE_SCHEMA_NAME: Final[str] = "meta_rule_frontmatter.schema.json"

_SCHEMA_FILENAMES: Final[dict[FrontmatterKind, str]] = {
    "vault_note": VAULT_NOTE_SCHEMA_NAME,
    "meta_rule": META_RULE_SCHEMA_NAME,
}

_USER_CONFIG_VARS: Final[frozenset[str]] = frozenset(
    {"GIT_CONFIG_GLOBAL", "GIT_CONFIG_SYSTEM", "GIT_CONFIG_NOSYSTEM"}
)
_QUARANTINE_VARS: Final[tuple[str, ...]] = (
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_QUARANTINE_PATH",
)
_SAFE_GIT_CONFIG: Final[tuple[str, ...]] = (
    "core.fsmonitor=false",
    "core.untrackedCache=false",
    "core.hooksPath=/dev/null",
    "core.symlinks=false",
    "color.ui=false",
)

_META_WIDENING_PATTERNS: Final[tuple[tuple[str, re.Pattern[str]], ...]] = (
    (
        "widening_english_directive",
        re.compile(
            r"\b(?:grant|allow|enable)\s+(?:unrestricted|all|arbitrary)?\s*"
            r"(?:write|tool|exec|shell|network|admin)\s+(?:access|permissions?|execution)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "widening_cjk_directive",
        re.compile(r"(?:允许直接写入|绕过审核|授予权限|放宽隐私|跳过门禁)"),
    ),
)

_DATE_RE: Final[re.Pattern[str]] = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATETIME_RE: Final[re.Pattern[str]] = re.compile(
    r"^\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:[Zz]|[+-]\d{2}:\d{2})$"
)
_REQUIRED_MSG_RE: Final[re.Pattern[str]] = re.compile(
    r"^['\"]([^'\"]+)['\"] is a required property"
)
_ADDITIONAL_MSG_RE: Final[re.Pattern[str]] = re.compile(r"\(['\"]([^'\"]+)['\"] was unexpected\)")
_OID_RE: Final[re.Pattern[str]] = re.compile(r"^[0-9a-fA-F]{40,64}$")

_VAULT_KNOWN_FIELDS: Final[frozenset[str]] = frozenset(
    {
        "privacy",
        "epistemic",
        "causal",
        "created_at",
        "updated_at",
        "valid_from",
        "valid_to",
        "expires",
    }
)


@dataclass(frozen=True, slots=True)
class CheckFinding:
    """Deterministic validation finding without raw secret content."""

    code: str
    severity: Literal["error", "warning"]
    path: str
    message: str
    rule: str | None = None
    line: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "path": self.path,
            "rule": self.rule,
            "line": self.line,
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class FrontmatterValidationResult:
    """Outcome of schema-based frontmatter validation."""

    ok: bool
    kind: FrontmatterKind
    backend_requested: SchemaBackend
    backend_used: str
    degraded_reason: str | None
    findings: tuple[CheckFinding, ...]
    metadata: Mapping[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class _SchemaViolation:
    instance_path: tuple[str | int, ...]
    keyword: str
    message: str
    missing_property: str | None = None


class _UniqueKeyLoader(yaml.SafeLoader):
    pass


def _unique_mapping(
    loader: yaml.SafeLoader, node: yaml.nodes.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in mapping:
            raise ValueError(f"duplicate frontmatter key: {key}")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping)


def schema_file_path(kind: FrontmatterKind) -> Path:
    """Return on-disk path to the packaged Draft 2020-12 JSON Schema for ``kind``."""

    filename = _SCHEMA_FILENAMES[kind]
    direct = Path(__file__).resolve().parent / "schemas" / filename
    if direct.is_file():
        return direct
    packaged = resources.files("memfw.meta").joinpath("schemas", filename)
    return Path(str(packaged))


def load_frontmatter_schema(kind: FrontmatterKind) -> dict[str, Any]:
    """Load the packaged JSON Schema dict for ``vault_note`` or ``meta_rule``."""

    filename = _SCHEMA_FILENAMES[kind]
    direct = Path(__file__).resolve().parent / "schemas" / filename
    if direct.is_file():
        raw_text = direct.read_text(encoding="utf-8")
    else:
        raw_text = (
            resources.files("memfw.meta").joinpath("schemas", filename).read_text(encoding="utf-8")
        )
    loaded = json.loads(raw_text)
    if not isinstance(loaded, dict):
        raise ValueError(f"schema '{filename}' must be a JSON object")
    return loaded


def to_jsonable_frontmatter(value: Any) -> Any:
    """Convert PyYAML-loaded frontmatter scalars/containers to strict JSON-safe objects."""

    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError("non-finite float is not valid JSON frontmatter")
        return value
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for raw_key, item in value.items():
            key_str = str(raw_key)
            if key_str in result:
                raise ValueError(f"duplicate frontmatter key: {key_str}")
            result[key_str] = to_jsonable_frontmatter(item)
        return result
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        return [to_jsonable_frontmatter(item) for item in value]
    raise ValueError(f"unsupported YAML frontmatter value type: {type(value).__name__}")


def extract_frontmatter(
    path: str, content: str
) -> tuple[dict[str, Any] | None, list[CheckFinding]]:
    """Split and parse YAML frontmatter, enforcing unique keys and JSON-safe conversion."""

    normalized = content.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        return None, [
            CheckFinding(
                code="frontmatter_missing",
                severity="error",
                path=path,
                message=f"Markdown file '{path}' is missing opening YAML frontmatter '---'.",
            )
        ]

    closing = normalized.find("\n---\n", 3)
    if closing >= 0:
        raw_yaml = normalized[4 : closing + 1]
    elif normalized.endswith("\n---"):
        raw_yaml = normalized[4:-3]
    else:
        return None, [
            CheckFinding(
                code="frontmatter_unclosed",
                severity="error",
                path=path,
                message=f"Markdown file '{path}' has unclosed YAML frontmatter.",
            )
        ]

    try:
        parsed = yaml.load(raw_yaml, Loader=_UniqueKeyLoader)
    except ValueError as exc:
        if "duplicate frontmatter key" in str(exc):
            return None, [
                CheckFinding(
                    code="frontmatter_duplicate_key",
                    severity="error",
                    path=path,
                    message=f"Duplicate frontmatter key detected in '{path}'.",
                )
            ]
        return None, [
            CheckFinding(
                code="frontmatter_invalid_yaml",
                severity="error",
                path=path,
                message=f"Invalid YAML frontmatter in '{path}' ({type(exc).__name__}).",
            )
        ]
    except yaml.YAMLError as exc:
        return None, [
            CheckFinding(
                code="frontmatter_invalid_yaml",
                severity="error",
                path=path,
                message=f"Invalid YAML frontmatter in '{path}' ({type(exc).__name__}).",
            )
        ]

    if not isinstance(parsed, dict):
        return None, [
            CheckFinding(
                code="frontmatter_invalid_yaml",
                severity="error",
                path=path,
                message=f"Frontmatter in '{path}' must be a YAML mapping.",
            )
        ]

    try:
        jsonable = to_jsonable_frontmatter(parsed)
    except ValueError as exc:
        if "duplicate frontmatter key" in str(exc):
            return None, [
                CheckFinding(
                    code="frontmatter_duplicate_key",
                    severity="error",
                    path=path,
                    message=f"Duplicate frontmatter key detected in '{path}'.",
                )
            ]
        return None, [
            CheckFinding(
                code="frontmatter_invalid_yaml",
                severity="error",
                path=path,
                message=f"Invalid frontmatter value in '{path}' ({type(exc).__name__}).",
            )
        ]

    return jsonable, []


def _is_iso_date_str(value: str) -> bool:
    if not _DATE_RE.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_iso_datetime_str(value: str) -> bool:
    if not _DATETIME_RE.fullmatch(value):
        return False
    normalized = value[:-1] + "+00:00" if value[-1] in ("Z", "z") else value
    try:
        parsed = datetime.fromisoformat(normalized)
    except ValueError:
        return False
    return parsed.tzinfo is not None


def _matches_json_type(value: Any, json_type: str) -> bool:
    if json_type == "null":
        return value is None
    if json_type == "boolean":
        return isinstance(value, bool)
    if json_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if json_type == "number":
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
        )
    if json_type == "string":
        return isinstance(value, str)
    if json_type == "array":
        return isinstance(value, list)
    if json_type == "object":
        return isinstance(value, Mapping)
    return True


def _json_equal(left: Any, right: Any) -> bool:
    if isinstance(left, bool) is not isinstance(right, bool):
        return False
    return bool(left == right)


def _translate_ecma_anchors(pattern: str) -> str:
    """Translate unescaped ECMA-262 ``^``/``$`` anchors outside ``[...]`` to ``\\A``/``\\Z``."""

    out: list[str] = []
    in_char_class = False
    escaped = False
    class_start_idx = -1
    for idx, ch in enumerate(pattern):
        if escaped:
            out.append(ch)
            escaped = False
            continue
        if ch == "\\":
            out.append(ch)
            escaped = True
            continue
        if ch == "[" and not in_char_class:
            in_char_class = True
            class_start_idx = idx
            out.append(ch)
            continue
        if ch == "]" and in_char_class:
            # Handle literal ']' immediately after '[' or '[^'.
            if idx == class_start_idx + 1 or (
                idx == class_start_idx + 2 and pattern[class_start_idx + 1] == "^"
            ):
                out.append(ch)
                continue
            in_char_class = False
            out.append(ch)
            continue
        if not in_char_class and ch == "^":
            out.append(r"\A")
        elif not in_char_class and ch == "$":
            out.append(r"\Z")
        else:
            out.append(ch)
    return "".join(out)


def _schema_with_ecma_anchors(node: Any) -> Any:
    if isinstance(node, list):
        return [_schema_with_ecma_anchors(item) for item in node]
    if not isinstance(node, Mapping):
        return node
    updated: dict[str, Any] = {}
    for key, val in node.items():
        if key == "pattern" and isinstance(val, str):
            updated[key] = _translate_ecma_anchors(val)
        else:
            updated[key] = _schema_with_ecma_anchors(val)
    return updated


def _resolve_local_ref(
    ref: str, root_schema: Mapping[str, Any]
) -> Mapping[str, Any] | None:
    if not ref.startswith("#/"):
        return None
    node: Any = root_schema
    for part in ref[2:].split("/"):
        unescaped = part.replace("~1", "/").replace("~0", "~")
        if not isinstance(node, Mapping) or unescaped not in node:
            return None
        node = node[unescaped]
    return node if isinstance(node, Mapping) else None


def _validate_node_builtin(
    value: Any,
    schema: Mapping[str, Any],
    root_schema: Mapping[str, Any],
    path: tuple[str | int, ...],
    seen_refs: frozenset[str],
) -> list[_SchemaViolation]:
    if "$ref" in schema:
        ref = str(schema["$ref"])
        if ref in seen_refs:
            return []
        target = _resolve_local_ref(ref, root_schema)
        if target is None:
            return [
                _SchemaViolation(
                    instance_path=path,
                    keyword="$ref",
                    message=f"unresolved schema reference {ref!r}",
                )
            ]
        return _validate_node_builtin(value, target, root_schema, path, seen_refs | {ref})

    violations: list[_SchemaViolation] = []

    if "type" in schema:
        raw_type = schema["type"]
        allowed_types = (raw_type,) if isinstance(raw_type, str) else tuple(raw_type)
        if not any(_matches_json_type(value, item) for item in allowed_types):
            violations.append(
                _SchemaViolation(
                    instance_path=path,
                    keyword="type",
                    message=f"expected type {raw_type!r}, got {type(value).__name__}",
                )
            )
            return violations

    if "const" in schema and not _json_equal(value, schema["const"]):
        violations.append(
            _SchemaViolation(
                instance_path=path,
                keyword="const",
                message="failed 'const' schema constraint",
            )
        )
        return violations

    if "enum" in schema and not any(_json_equal(value, item) for item in schema["enum"]):
        violations.append(
            _SchemaViolation(
                instance_path=path,
                keyword="enum",
                message="failed 'enum' schema constraint",
            )
        )
        return violations

    if "not" in schema:
        not_sub = schema["not"]
        if isinstance(not_sub, Mapping) and not _validate_node_builtin(
            value, not_sub, root_schema, path, seen_refs
        ):
            violations.append(
                _SchemaViolation(
                    instance_path=path,
                    keyword="not",
                    message="value matched disallowed 'not' subschema",
                )
            )
            return violations

    if "allOf" in schema:
        for sub in schema["allOf"]:
            if isinstance(sub, Mapping):
                violations.extend(
                    _validate_node_builtin(value, sub, root_schema, path, seen_refs)
                )

    if "anyOf" in schema:
        any_subs = [sub for sub in schema["anyOf"] if isinstance(sub, Mapping)]
        if any_subs and not any(
            not _validate_node_builtin(value, sub, root_schema, path, seen_refs)
            for sub in any_subs
        ):
            violations.append(
                _SchemaViolation(
                    instance_path=path,
                    keyword="anyOf",
                    message="failed 'anyOf' schema constraint",
                )
            )
            return violations

    if "oneOf" in schema:
        one_subs = [sub for sub in schema["oneOf"] if isinstance(sub, Mapping)]
        matches = sum(
            1
            for sub in one_subs
            if not _validate_node_builtin(value, sub, root_schema, path, seen_refs)
        )
        if one_subs and matches != 1:
            violations.append(
                _SchemaViolation(
                    instance_path=path,
                    keyword="oneOf",
                    message=f"failed 'oneOf' schema constraint (matched {matches}, expected 1)",
                )
            )
            return violations

    if isinstance(value, str):
        if "minLength" in schema and len(value) < int(schema["minLength"]):
            violations.append(
                _SchemaViolation(
                    instance_path=path,
                    keyword="minLength",
                    message=f"failed 'minLength' schema constraint ({schema['minLength']})",
                )
            )
            return violations
        if "maxLength" in schema and len(value) > int(schema["maxLength"]):
            violations.append(
                _SchemaViolation(
                    instance_path=path,
                    keyword="maxLength",
                    message=f"failed 'maxLength' schema constraint ({schema['maxLength']})",
                )
            )
            return violations
        if "pattern" in schema:
            strict_pat = _translate_ecma_anchors(str(schema["pattern"]))
            if re.search(strict_pat, value) is None:
                violations.append(
                    _SchemaViolation(
                        instance_path=path,
                        keyword="pattern",
                        message="failed 'pattern' schema constraint",
                    )
                )
                return violations
        fmt = schema.get("format")
        if fmt == "date" and not _is_iso_date_str(value):
            violations.append(
                _SchemaViolation(
                    instance_path=path,
                    keyword="format",
                    message="invalid ISO date (expected YYYY-MM-DD)",
                )
            )
            return violations
        if fmt == "date-time" and not _is_iso_datetime_str(value):
            violations.append(
                _SchemaViolation(
                    instance_path=path,
                    keyword="format",
                    message="invalid ISO/RFC 3339 date-time",
                )
            )
            return violations

    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            violations.append(
                _SchemaViolation(
                    instance_path=path,
                    keyword="minimum",
                    message=f"failed 'minimum' schema constraint ({schema['minimum']})",
                )
            )
            return violations
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            violations.append(
                _SchemaViolation(
                    instance_path=path,
                    keyword="exclusiveMinimum",
                    message=(
                        f"failed 'exclusiveMinimum' schema constraint "
                        f"({schema['exclusiveMinimum']})"
                    ),
                )
            )
            return violations
        if "maximum" in schema and value > schema["maximum"]:
            violations.append(
                _SchemaViolation(
                    instance_path=path,
                    keyword="maximum",
                    message=f"failed 'maximum' schema constraint ({schema['maximum']})",
                )
            )
            return violations
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            violations.append(
                _SchemaViolation(
                    instance_path=path,
                    keyword="exclusiveMaximum",
                    message=(
                        f"failed 'exclusiveMaximum' schema constraint "
                        f"({schema['exclusiveMaximum']})"
                    ),
                )
            )
            return violations

    if isinstance(value, list):
        if "minItems" in schema and len(value) < int(schema["minItems"]):
            violations.append(
                _SchemaViolation(
                    instance_path=path,
                    keyword="minItems",
                    message=f"array has {len(value)} items (< minItems {schema['minItems']})",
                )
            )
            return violations
        if "maxItems" in schema and len(value) > int(schema["maxItems"]):
            violations.append(
                _SchemaViolation(
                    instance_path=path,
                    keyword="maxItems",
                    message=f"array has {len(value)} items (> maxItems {schema['maxItems']})",
                )
            )
            return violations
        item_schema = schema.get("items")
        if isinstance(item_schema, Mapping):
            for idx, item in enumerate(value):
                violations.extend(
                    _validate_node_builtin(
                        item, item_schema, root_schema, (*path, idx), seen_refs
                    )
                )

    if isinstance(value, Mapping):
        for req in schema.get("required", ()):
            req_str = str(req)
            if req_str not in value:
                violations.append(
                    _SchemaViolation(
                        instance_path=path,
                        keyword="required",
                        message=f"'{req_str}' is a required property",
                        missing_property=req_str,
                    )
                )
        props = schema.get("properties", {})
        if isinstance(props, Mapping):
            for prop_key, prop_schema in props.items():
                if prop_key in value and isinstance(prop_schema, Mapping):
                    violations.extend(
                        _validate_node_builtin(
                            value[prop_key],
                            prop_schema,
                            root_schema,
                            (*path, str(prop_key)),
                            seen_refs,
                        )
                    )
        addl = schema.get("additionalProperties", True)
        known_props = set(props.keys()) if isinstance(props, Mapping) else set()
        for key, item_val in value.items():
            key_str = str(key)
            if key_str in known_props:
                continue
            if addl is False:
                violations.append(
                    _SchemaViolation(
                        instance_path=(*path, key_str),
                        keyword="additionalProperties",
                        message=f"Additional property '{key_str}' is not allowed.",
                    )
                )
            elif isinstance(addl, Mapping):
                violations.extend(
                    _validate_node_builtin(
                        item_val, addl, root_schema, (*path, key_str), seen_refs
                    )
                )

    return violations


def _validate_builtin(
    instance: Mapping[str, Any], schema: Mapping[str, Any]
) -> list[_SchemaViolation]:
    return _validate_node_builtin(instance, schema, schema, (), frozenset())


def _build_jsonschema_format_checker() -> Any:
    if _jsonschema is None:
        return None
    checker = _jsonschema.FormatChecker()

    def _check_date(value: object) -> bool:
        return isinstance(value, str) and _is_iso_date_str(value)

    def _check_datetime(value: object) -> bool:
        return isinstance(value, str) and _is_iso_datetime_str(value)

    checker.checks("date")(_check_date)
    checker.checks("date-time")(_check_datetime)
    return checker


def _validate_with_jsonschema_pkg(
    instance: Mapping[str, Any], schema: Mapping[str, Any]
) -> list[_SchemaViolation]:
    assert _jsonschema is not None
    strict_schema = _schema_with_ecma_anchors(dict(schema))
    validator = _jsonschema.Draft202012Validator(
        strict_schema, format_checker=_build_jsonschema_format_checker()
    )
    violations: list[_SchemaViolation] = []
    for err in sorted(validator.iter_errors(dict(instance)), key=lambda e: list(e.path)):
        missing_prop: str | None = None
        raw_msg = str(err.message)
        if err.validator == "required":
            match = _REQUIRED_MSG_RE.match(raw_msg)
            if match is not None:
                missing_prop = match.group(1)
        inst_path = tuple(p for p in err.path)
        if err.validator == "additionalProperties" and not inst_path:
            add_match = _ADDITIONAL_MSG_RE.search(raw_msg)
            if add_match is not None:
                inst_path = (add_match.group(1),)
        keyword = str(err.validator or "schema")
        safe_msg = (
            f"'{missing_prop}' is a required property"
            if missing_prop is not None
            else f"failed '{keyword}' schema constraint"
        )
        violations.append(
            _SchemaViolation(
                instance_path=inst_path,
                keyword=keyword,
                message=safe_msg,
                missing_property=missing_prop,
            )
        )
    return violations


def _parse_jsonpath(raw_path: str) -> tuple[str | int, ...]:
    text = raw_path.strip()
    if not text or text == "$":
        return ()
    if text.startswith("$"):
        text = text[1:]
    parts: list[str | int] = []
    idx = 0
    n = len(text)
    while idx < n:
        ch = text[idx]
        if ch == ".":
            idx += 1
            start = idx
            while idx < n and text[idx] not in ".[":
                idx += 1
            if idx > start:
                parts.append(text[start:idx])
        elif ch == "[":
            end = text.find("]", idx + 1)
            if end < 0:
                break
            inner = text[idx + 1 : end].strip()
            if (inner.startswith("'") and inner.endswith("'")) or (
                inner.startswith('"') and inner.endswith('"')
            ):
                parts.append(inner[1:-1])
            else:
                try:
                    parts.append(int(inner))
                except ValueError:
                    parts.append(inner)
            idx = end + 1
        else:
            start = idx
            while idx < n and text[idx] not in ".[":
                idx += 1
            if idx > start:
                parts.append(text[start:idx])
    return tuple(parts)


def _resolve_executable(command_or_path: str | Path) -> str | None:
    raw = str(command_or_path).strip()
    if not raw:
        return None
    if os.sep in raw or "/" in raw or "\\" in raw:
        candidate = Path(raw)
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
        return None
    return shutil.which(raw)


def _effective_schema_for_validation(
    kind: FrontmatterKind, required_keys: Sequence[str]
) -> tuple[dict[str, Any], bool]:
    base_schema = load_frontmatter_schema(kind)
    req_tuple = tuple(required_keys)
    if kind == "meta_rule" or req_tuple == ("id", "title"):
        return base_schema, False
    customized = copy.deepcopy(base_schema)
    customized["required"] = list(req_tuple)
    props = customized.setdefault("properties", {})
    if isinstance(props, dict):
        for key in req_tuple:
            if key not in props:
                props[key] = {"type": "string", "minLength": 1, "pattern": r"\S"}
            elif key in _VAULT_KNOWN_FIELDS:
                props[key] = {
                    "allOf": [
                        props[key],
                        {"type": "string", "minLength": 1, "pattern": r"\S"},
                    ]
                }
    return customized, True


def _extract_check_jsonschema_payload_violations(
    payload: Mapping[str, Any],
) -> tuple[list[_SchemaViolation], int]:
    violations: list[_SchemaViolation] = []
    parse_error_count = 0

    def _consume_error_list(items: Any) -> None:
        if not isinstance(items, list):
            return
        for item in items:
            if not isinstance(item, Mapping):
                continue
            raw_path = str(item.get("path") or "$")
            raw_msg = str(item.get("message") or "")
            validator = str(item.get("validator") or "")
            inst_path = _parse_jsonpath(raw_path)
            missing_prop: str | None = None
            req_match = _REQUIRED_MSG_RE.match(raw_msg)
            if req_match is not None and (validator in ("", "required") or not inst_path):
                missing_prop = req_match.group(1)
                validator = validator or "required"
            if not inst_path:
                add_match = _ADDITIONAL_MSG_RE.search(raw_msg)
                if add_match is not None:
                    inst_path = (add_match.group(1),)
                    validator = validator or "additionalProperties"
            keyword = validator or "schema"
            safe_msg = (
                f"'{missing_prop}' is a required property"
                if missing_prop is not None
                else f"failed '{keyword}' schema constraint"
            )
            violations.append(
                _SchemaViolation(
                    instance_path=inst_path,
                    keyword=keyword,
                    message=safe_msg,
                    missing_property=missing_prop,
                )
            )

    def _consume_parse_list(items: Any) -> None:
        nonlocal parse_error_count
        if isinstance(items, list):
            parse_error_count += len(items)

    _consume_error_list(payload.get("errors"))
    _consume_parse_list(payload.get("parse_errors"))
    files = payload.get("files")
    if isinstance(files, list):
        for file_entry in files:
            if isinstance(file_entry, Mapping):
                _consume_error_list(file_entry.get("errors"))
                _consume_parse_list(file_entry.get("parse_errors"))
    return violations, parse_error_count


def _run_check_jsonschema_subprocess(
    *,
    path: str,
    executable: str,
    instance: Mapping[str, Any],
    kind: FrontmatterKind,
    schema: Mapping[str, Any],
    needs_temp_schema: bool,
    timeout_seconds: float,
) -> tuple[list[_SchemaViolation], list[CheckFinding]]:
    with tempfile.TemporaryDirectory(prefix="memfw-check-jsonschema-") as tmpdir:
        tmp_root = Path(tmpdir)
        instance_path = tmp_root / "frontmatter.json"
        instance_path.write_text(
            json.dumps(dict(instance), ensure_ascii=False, indent=2, allow_nan=False),
            encoding="utf-8",
        )
        if needs_temp_schema:
            schema_path = tmp_root / "schema.json"
            schema_path.write_text(
                json.dumps(dict(schema), ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        else:
            schema_path = schema_file_path(kind)

        cmd = [
            executable,
            "--schemafile",
            str(schema_path),
            "-o",
            "json",
            str(instance_path),
        ]
        try:
            proc = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            return [], [
                CheckFinding(
                    code="frontmatter_schema_timeout",
                    severity="error",
                    path=path,
                    rule="check-jsonschema",
                    message=(
                        f"check-jsonschema timed out after {timeout_seconds}s validating '{path}'."
                    ),
                )
            ]
        except OSError as exc:
            return [], [
                CheckFinding(
                    code="frontmatter_schema_backend_error",
                    severity="error",
                    path=path,
                    rule="check-jsonschema",
                    message=(
                        f"check-jsonschema failed to execute for '{path}' ({type(exc).__name__})."
                    ),
                )
            ]

    stdout_text = proc.stdout.strip()
    parsed_json: Mapping[str, Any] | None = None
    if stdout_text:
        try:
            loaded = json.loads(stdout_text)
            if isinstance(loaded, Mapping):
                parsed_json = loaded
        except json.JSONDecodeError:
            parsed_json = None

    if parsed_json is None:
        return [], [
            CheckFinding(
                code="frontmatter_schema_backend_error",
                severity="error",
                path=path,
                rule="check-jsonschema",
                message=(
                    f"check-jsonschema returned invalid/empty JSON for '{path}' "
                    f"(exit={proc.returncode}; output redacted)."
                ),
            )
        ]

    violations, parse_error_count = _extract_check_jsonschema_payload_violations(parsed_json)
    extra_findings: list[CheckFinding] = []
    if parse_error_count > 0:
        extra_findings.append(
            CheckFinding(
                code="frontmatter_schema_backend_error",
                severity="error",
                path=path,
                rule="check-jsonschema",
                message=(
                    f"check-jsonschema reported {parse_error_count} parse error(s) for '{path}' "
                    "(details redacted)."
                ),
            )
        )

    status_val = str(parsed_json.get("status", "")).strip().lower()
    if proc.returncode == 0:
        if status_val not in {"ok", "pass"} and not violations and not extra_findings:
            extra_findings.append(
                CheckFinding(
                    code="frontmatter_schema_backend_error",
                    severity="error",
                    path=path,
                    rule="check-jsonschema",
                    message=(
                        f"check-jsonschema exited 0 with unexpected status "
                        f"'{status_val or 'missing'}' for '{path}'."
                    ),
                )
            )
        return violations, extra_findings

    if not violations and not extra_findings:
        extra_findings.append(
            CheckFinding(
                code="frontmatter_schema_backend_error",
                severity="error",
                path=path,
                rule="check-jsonschema",
                message=(
                    f"check-jsonschema failed for '{path}' with exit status {proc.returncode} "
                    "(output redacted)."
                ),
            )
        )
    return violations, extra_findings


def _map_schema_violation_to_finding(
    path: str,
    kind: FrontmatterKind,
    violation: _SchemaViolation,
    required_keys: Sequence[str],
    metadata: Mapping[str, Any],
) -> CheckFinding:
    top_field: str | None = violation.missing_property
    if top_field is None and violation.instance_path:
        top_field = str(violation.instance_path[0])

    if kind == "meta_rule":
        if top_field == "effect":
            return CheckFinding(
                code="meta_rule_widening",
                severity="error",
                path=path,
                rule="effect_must_be_narrow",
                message=f"Meta rule '{path}' must have effect='narrow'.",
            )
        field_hint = f" on '{top_field}'" if top_field else ""
        return CheckFinding(
            code="meta_rule_invalid",
            severity="error",
            path=path,
            message=f"Meta rule '{path}' failed schema check{field_hint}: {violation.message}.",
        )

    req_set = set(required_keys)
    if top_field is not None and top_field in req_set:
        if top_field in _VAULT_KNOWN_FIELDS:
            raw_val = metadata.get(top_field)
            is_non_empty_str = isinstance(raw_val, str) and bool(raw_val.strip())
            if not is_non_empty_str:
                return CheckFinding(
                    code="frontmatter_missing_field",
                    severity="error",
                    path=path,
                    rule=top_field,
                    message=f"Markdown file '{path}' missing required non-empty key '{top_field}'.",
                )
        else:
            return CheckFinding(
                code="frontmatter_missing_field",
                severity="error",
                path=path,
                rule=top_field,
                message=f"Markdown file '{path}' missing required non-empty key '{top_field}'.",
            )
    if top_field is not None:
        return CheckFinding(
            code="frontmatter_invalid_field",
            severity="error",
            path=path,
            rule=top_field,
            message=f"Invalid '{top_field}' value in '{path}': {violation.message}.",
        )
    return CheckFinding(
        code="frontmatter_invalid_field",
        severity="error",
        path=path,
        message=f"Frontmatter in '{path}' failed schema validation: {violation.message}.",
    )


def _check_meta_widening_text(path: str, metadata: Mapping[str, Any]) -> list[CheckFinding]:
    rule_text = metadata.get("rule")
    if not isinstance(rule_text, str) or not rule_text.strip():
        return []
    findings: list[CheckFinding] = []
    for pat_name, pat in _META_WIDENING_PATTERNS:
        if pat.search(rule_text) is not None:
            findings.append(
                CheckFinding(
                    code="meta_rule_widening",
                    severity="error",
                    path=path,
                    rule=pat_name,
                    message=(
                        f"Meta rule '{path}' contains permission-widening directive ({pat_name})."
                    ),
                )
            )
    return findings


def _dedupe_findings(findings: Sequence[CheckFinding]) -> tuple[CheckFinding, ...]:
    missing_fields = {
        (item.path, item.rule)
        for item in findings
        if item.code == "frontmatter_missing_field" and item.rule is not None
    }
    seen: set[tuple[str, str, str, str | None]] = set()
    unique: list[CheckFinding] = []
    for item in findings:
        if (
            item.code == "frontmatter_invalid_field"
            and item.rule is not None
            and (item.path, item.rule) in missing_fields
        ):
            continue
        key = (item.code, item.severity, item.path, item.rule)
        dedupe_key: tuple[str, str, str, str | None] = (
            (item.code, item.severity, item.path, item.message)
            if item.code == "meta_rule_invalid"
            else key
        )
        if dedupe_key in seen:
            continue
        seen.add(dedupe_key)
        unique.append(item)
    return tuple(unique)


def validate_frontmatter_with_schema(
    path: str,
    content: str,
    *,
    kind: FrontmatterKind | None = None,
    required_keys: Sequence[str] = ("id", "title"),
    meta_prefixes: Sequence[str] = ("meta/",),
    backend: SchemaBackend = "auto",
    check_jsonschema_bin: str | Path = "check-jsonschema",
    timeout_seconds: float = 10.0,
) -> FrontmatterValidationResult:
    """Extract and validate Markdown YAML frontmatter against Draft 2020-12 JSON Schemas."""

    if backend not in ALLOWED_SCHEMA_BACKENDS:
        raise ValueError(
            f"backend must be one of {ALLOWED_SCHEMA_BACKENDS}, got {backend!r}"
        )
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be > 0")

    path_cf = path.casefold()
    resolved_kind: FrontmatterKind = kind or (
        "meta_rule"
        if any(path_cf.startswith(prefix.casefold()) for prefix in meta_prefixes)
        else "vault_note"
    )

    metadata, parse_findings = extract_frontmatter(path, content)
    if metadata is None:
        return FrontmatterValidationResult(
            ok=False,
            kind=resolved_kind,
            backend_requested=backend,
            backend_used="yaml-extract",
            degraded_reason=None,
            findings=tuple(parse_findings),
            metadata=None,
        )

    schema, needs_temp_schema = _effective_schema_for_validation(resolved_kind, required_keys)
    exe = _resolve_executable(check_jsonschema_bin)
    degraded_reason: str | None = None
    backend_used: str
    violations: list[_SchemaViolation] = []
    findings: list[CheckFinding] = []

    if backend == "check-jsonschema":
        backend_used = "check-jsonschema"
        if exe is None:
            degraded_reason = "check_jsonschema_not_installed"
            findings.append(
                CheckFinding(
                    code="frontmatter_schema_backend_unavailable",
                    severity="error",
                    path=path,
                    rule="check-jsonschema",
                    message=(
                        f"Explicit schema backend 'check-jsonschema' is not installed or not "
                        f"executable ({check_jsonschema_bin!r}); failing closed for '{path}'."
                    ),
                )
            )
            return FrontmatterValidationResult(
                ok=False,
                kind=resolved_kind,
                backend_requested=backend,
                backend_used=backend_used,
                degraded_reason=degraded_reason,
                findings=tuple(findings),
                metadata=metadata,
            )
        violations, sub_findings = _run_check_jsonschema_subprocess(
            path=path,
            executable=exe,
            instance=metadata,
            kind=resolved_kind,
            schema=schema,
            needs_temp_schema=needs_temp_schema,
            timeout_seconds=timeout_seconds,
        )
        findings.extend(sub_findings)
    elif backend == "jsonschema":
        backend_used = "jsonschema"
        if _jsonschema is None:
            degraded_reason = "jsonschema_not_installed"
            findings.append(
                CheckFinding(
                    code="frontmatter_schema_backend_unavailable",
                    severity="error",
                    path=path,
                    rule="jsonschema",
                    message=(
                        f"Explicit schema backend 'jsonschema' is not installed; "
                        f"failing closed for '{path}'."
                    ),
                )
            )
            return FrontmatterValidationResult(
                ok=False,
                kind=resolved_kind,
                backend_requested=backend,
                backend_used=backend_used,
                degraded_reason=degraded_reason,
                findings=tuple(findings),
                metadata=metadata,
            )
        violations = _validate_with_jsonschema_pkg(metadata, schema)
    elif backend == "builtin":
        backend_used = "builtin"
        violations = _validate_builtin(metadata, schema)
    else:  # backend == "auto"
        if exe is not None:
            backend_used = "check-jsonschema"
            violations, sub_findings = _run_check_jsonschema_subprocess(
                path=path,
                executable=exe,
                instance=metadata,
                kind=resolved_kind,
                schema=schema,
                needs_temp_schema=needs_temp_schema,
                timeout_seconds=timeout_seconds,
            )
            findings.extend(sub_findings)
        elif _jsonschema is not None:
            backend_used = "jsonschema"
            degraded_reason = "check_jsonschema_not_installed"
            violations = _validate_with_jsonschema_pkg(metadata, schema)
        else:
            backend_used = "builtin"
            degraded_reason = "check_jsonschema_and_jsonschema_not_installed"
            violations = _validate_builtin(metadata, schema)

    for violation in violations:
        findings.append(
            _map_schema_violation_to_finding(
                path, resolved_kind, violation, required_keys, metadata
            )
        )

    if resolved_kind == "meta_rule":
        findings.extend(_check_meta_widening_text(path, metadata))

    deduped = _dedupe_findings(findings)
    return FrontmatterValidationResult(
        ok=not any(f.severity == "error" for f in deduped),
        kind=resolved_kind,
        backend_requested=backend,
        backend_used=backend_used,
        degraded_reason=degraded_reason,
        findings=deduped,
        metadata=metadata,
    )


def render_precommit_config(
    *,
    python_executable: str | Path = "python3",
    prereceive_config_path: str | Path | None = None,
    check_jsonschema_rev: str = "0.39.0",
    vault_note_schema_path: str | Path = (
        "/etc/memfw/schemas/vault_note_frontmatter.schema.json"
    ),
    meta_rule_schema_path: str | Path = (
        "/etc/memfw/schemas/meta_rule_frontmatter.schema.json"
    ),
) -> str:
    """Render a standard ``.pre-commit-config.yaml`` combining check-jsonschema and memfw."""

    vault_schema_p = Path(vault_note_schema_path)
    meta_schema_p = Path(meta_rule_schema_path)
    if not vault_schema_p.is_absolute() or not meta_schema_p.is_absolute():
        raise ValueError(
            "vault_note_schema_path and meta_rule_schema_path must be absolute paths"
        )
    if prereceive_config_path is not None and not Path(prereceive_config_path).is_absolute():
        raise ValueError("prereceive_config_path must be an absolute path")

    memfw_entry_parts = [
        shlex.quote(str(python_executable)),
        "-I",
        "-m",
        "memfw.meta.frontmatter_schema",
    ]
    if prereceive_config_path is not None:
        memfw_entry_parts.extend(["--config", shlex.quote(str(prereceive_config_path))])
    memfw_entry_parts.append("--")

    payload = {
        "repos": [
            {
                "repo": "https://github.com/python-jsonschema/check-jsonschema",
                "rev": check_jsonschema_rev,
                "hooks": [
                    {
                        "id": "check-jsonschema",
                        "name": "Validate structured meta frontmatter exports",
                        "files": r"^meta/.*\.(json|ya?ml)$",
                        "args": ["--schemafile", str(meta_schema_p)],
                    },
                    {
                        "id": "check-jsonschema",
                        "name": "Validate structured vault note exports",
                        "files": r"^files/.*\.(json|ya?ml)$",
                        "args": ["--schemafile", str(vault_schema_p)],
                    },
                ],
            },
            {
                "repo": "local",
                "hooks": [
                    {
                        "id": "memfw-frontmatter-schema",
                        "name": "Validate Markdown YAML frontmatter via memfw",
                        "entry": " ".join(memfw_entry_parts),
                        "language": "system",
                        "types": ["markdown"],
                        "pass_filenames": True,
                    }
                ],
            },
        ]
    }
    return yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)


def _is_zero_oid(oid: str) -> bool:
    return len(oid) in (40, 64) and set(oid) == {"0"}


def _path_under_dir(raw_path: str, base_resolved: Path) -> bool:
    try:
        target = Path(raw_path).resolve()
    except OSError:
        return False
    return target == base_resolved or base_resolved in target.parents


def _bare_read_env(repo_path: Path, environ: Mapping[str, str] | None) -> dict[str, str]:
    src_env = environ if environ is not None else os.environ
    repo_resolved = repo_path.resolve()

    keep_quarantine = False
    raw_q = src_env.get("GIT_QUARANTINE_PATH")
    raw_obj = src_env.get("GIT_OBJECT_DIRECTORY")
    raw_dir = src_env.get("GIT_DIR")
    if raw_q and _path_under_dir(raw_q, repo_resolved):
        keep_quarantine = True
    elif raw_obj and _path_under_dir(raw_obj, repo_resolved):
        keep_quarantine = True
    elif raw_dir and _path_under_dir(raw_dir, repo_resolved) and raw_obj:
        keep_quarantine = True

    allowed = set(_USER_CONFIG_VARS)
    if keep_quarantine:
        allowed.update(_QUARANTINE_VARS)

    env = {
        k: v
        for k, v in src_env.items()
        if not k.startswith("GIT_") or k in allowed
    }
    env.update({"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})
    return env


def _clean_worktree_env(
    repo_path: Path, git_dir: Path, environ: Mapping[str, str] | None
) -> dict[str, str]:
    src_env = environ if environ is not None else os.environ
    repo_resolved = repo_path.resolve()
    git_resolved = git_dir.resolve()

    alt_dirs: list[str] = []
    for var_name in ("GIT_QUARANTINE_PATH", "GIT_OBJECT_DIRECTORY"):
        raw_val = src_env.get(var_name)
        if raw_val and (
            _path_under_dir(raw_val, repo_resolved) or _path_under_dir(raw_val, git_resolved)
        ):
            resolved = str(Path(raw_val).resolve())
            if resolved not in alt_dirs:
                alt_dirs.append(resolved)

    objects_dir = (git_resolved / "objects").resolve()
    if objects_dir.is_dir() and str(objects_dir) not in alt_dirs:
        alt_dirs.append(str(objects_dir))

    raw_alt = src_env.get("GIT_ALTERNATE_OBJECT_DIRECTORIES", "")
    for item in raw_alt.split(os.pathsep):
        if item:
            p = Path(item).resolve()
            if p.is_dir() and str(p) not in alt_dirs:
                alt_dirs.append(str(p))

    env = {
        k: v
        for k, v in src_env.items()
        if not k.startswith("GIT_") or k in _USER_CONFIG_VARS
    }
    if alt_dirs:
        env["GIT_ALTERNATE_OBJECT_DIRECTORIES"] = os.pathsep.join(alt_dirs)
    env.update({"GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"})
    return env


def _run_git_in_dir(
    cwd: Path,
    *args: str,
    env: Mapping[str, str],
    timeout: float,
    git_dir: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    cmd = ["git"]
    if git_dir is not None:
        cmd.extend(["--git-dir", str(git_dir)])
    else:
        cmd.extend(["-C", str(cwd)])
    for setting in _SAFE_GIT_CONFIG:
        cmd.extend(["-c", setting])
    cmd.extend(args)
    return subprocess.run(
        cmd,
        env=dict(env),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _resolve_from_ref_for_new_branch(
    git_dir: Path,
    new_oid: str,
    *,
    bare_env: Mapping[str, str],
    timeout: float,
    refname: str | None,
) -> str | None:
    refs_proc = _run_git_in_dir(
        git_dir,
        "for-each-ref",
        "--format=%(refname)%00%(objectname)",
        env=bare_env,
        timeout=timeout,
        git_dir=git_dir,
    )
    if refs_proc.returncode != 0:
        raise RuntimeError(f"git for-each-ref failed (rc={refs_proc.returncode})")

    other_oids: list[str] = []
    for line in refs_proc.stdout.splitlines():
        if "\x00" not in line:
            continue
        rname, oid = line.split("\x00", 1)
        if refname is not None:
            if rname != refname and oid:
                other_oids.append(oid)
        elif oid and oid != new_oid:
            other_oids.append(oid)

    rev_args = ["rev-list", "--topo-order", new_oid]
    if other_oids:
        rev_args.append("--not")
        rev_args.extend(other_oids)
    rev_proc = _run_git_in_dir(
        git_dir, *rev_args, env=bare_env, timeout=timeout, git_dir=git_dir
    )
    if rev_proc.returncode != 0:
        raise RuntimeError(f"git rev-list failed (rc={rev_proc.returncode})")
    commits = [line.strip() for line in rev_proc.stdout.splitlines() if line.strip()]
    if not commits:
        return new_oid

    oldest = commits[-1]
    parents_proc = _run_git_in_dir(
        git_dir,
        "rev-list",
        "--parents",
        "-n",
        "1",
        oldest,
        env=bare_env,
        timeout=timeout,
        git_dir=git_dir,
    )
    if parents_proc.returncode != 0:
        raise RuntimeError(f"git rev-list --parents failed (rc={parents_proc.returncode})")
    parent_tokens = parents_proc.stdout.strip().split()[1:]
    commit_set = set(commits)
    if parent_tokens and parent_tokens[0] not in commit_set:
        return parent_tokens[0]
    return None


def _find_symlink_in_index(wt: Path, *, env: Mapping[str, str], timeout: float) -> str | None:
    proc = _run_git_in_dir(wt, "ls-files", "-s", "-z", env=env, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"git ls-files -s failed (rc={proc.returncode})")
    for rec in proc.stdout.split("\x00"):
        if not rec:
            continue
        meta, sep, path_part = rec.partition("\t")
        if not sep:
            continue
        parts = meta.split()
        if parts and parts[0] == "120000":
            return path_part
    return None


class _UnsafePrecommitPathError(ValueError):
    """Raised when a pushed tree contains a leading-dash path unsafe for CLI argv."""

    def __init__(self, path: str) -> None:
        super().__init__(path)
        self.path = path


def _find_leading_dash_path(paths: Sequence[str]) -> str | None:
    for item in paths:
        if item.startswith("-"):
            return item
    return None


def _list_wt_files(wt: Path, *, env: Mapping[str, str], timeout: float) -> list[str]:
    proc = _run_git_in_dir(wt, "ls-files", "-z", env=env, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"git ls-files failed (rc={proc.returncode})")
    return [item for item in proc.stdout.split("\x00") if item and (wt / item).is_file()]


def _precommit_selection_args(
    wt: Path,
    git_dir: Path,
    old_oid: str,
    new_oid: str,
    *,
    bare_env: Mapping[str, str],
    wt_env: Mapping[str, str],
    timeout: float,
    refname: str | None,
) -> list[str] | None:
    """Return CLI target flags (``--from-ref/--to-ref``, ``--files``, or ``--all-files``).

    Returns ``None`` when no files exist to validate (e.g., deletion-only force push),
    and raises ``_UnsafePrecommitPathError`` when any candidate file starts with ``-``.
    """

    from_ref: str | None
    if _is_zero_oid(old_oid):
        from_ref = _resolve_from_ref_for_new_branch(
            git_dir,
            new_oid,
            bare_env=bare_env,
            timeout=timeout,
            refname=refname,
        )
    else:
        from_ref = old_oid

    if from_ref is not None:
        mb_proc = _run_git_in_dir(
            wt, "merge-base", from_ref, new_oid, env=wt_env, timeout=timeout
        )
        merge_base = mb_proc.stdout.strip() if mb_proc.returncode == 0 else ""
        diff_base = merge_base or from_ref
        diff_proc = _run_git_in_dir(
            wt,
            "diff",
            "--name-only",
            "--no-ext-diff",
            "-z",
            diff_base,
            new_oid,
            "--",
            env=wt_env,
            timeout=timeout,
        )
        if diff_proc.returncode != 0:
            raise RuntimeError(f"git diff failed (rc={diff_proc.returncode})")
        changed = [
            rel
            for rel in diff_proc.stdout.split("\x00")
            if rel and (wt / rel).is_file()
        ]
        bad_changed = _find_leading_dash_path(changed)
        if bad_changed is not None:
            raise _UnsafePrecommitPathError(bad_changed)
        if merge_base:
            return ["--from-ref", from_ref, "--to-ref", new_oid]

        # No merge-base (e.g. non-fast-forward unrelated force-push): diff changed files directly.
        if not changed:
            return None
        if len(changed) <= 500:
            return ["--files", *changed]
        bad_tracked = _find_leading_dash_path(_list_wt_files(wt, env=wt_env, timeout=timeout))
        if bad_tracked is not None:
            raise _UnsafePrecommitPathError(bad_tracked)
        return ["--all-files"]

    tracked = _list_wt_files(wt, env=wt_env, timeout=timeout)
    bad_tracked = _find_leading_dash_path(tracked)
    if bad_tracked is not None:
        raise _UnsafePrecommitPathError(bad_tracked)
    if not tracked:
        return ["--all-files"]
    return ["--files", *tracked] if len(tracked) <= 500 else ["--all-files"]


def run_precommit_on_refs(
    repo_dir: Path | str,
    old_oid: str,
    new_oid: str,
    *,
    config_path: Path | str | None,
    precommit_bin: str | Path = "pre-commit",
    timeout_seconds: float = 30.0,
    git_env: Mapping[str, str] | None = None,
    refname: str | None = None,
) -> list[CheckFinding]:
    """Run ``pre-commit`` safely against pushed refs in a bare or worktree repository.

    Works against bare repositories and active git ``pre-receive`` quarantine
    directories by materializing ``new_oid`` into an isolated temporary git
    worktree with ``core.symlinks=false``, quarantine-free git env, and alternate
    object directories. Rejects git symlinks (``120000``) before checkout. When
    no common baseline commit exists (initial push, orphan branch, or unrelated
    force-push), passes ``--files`` / ``--all-files`` instead of an empty tree
    OID to ``--from-ref``. Fails closed when ``pre-commit`` or its config is
    missing, times out, or returns non-zero.
    """

    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be > 0")
    if _is_zero_oid(new_oid):
        return []

    cfg_label = str(config_path) if config_path is not None else ".pre-commit-config.yaml"
    if config_path is None:
        return [
            CheckFinding(
                code="precommit_config_missing",
                severity="error",
                path=cfg_label,
                rule="pre-commit",
                message="pre_commit_enabled=True requires a configured pre_commit_config_path.",
            )
        ]
    cfg_path = Path(config_path)
    if cfg_path.is_symlink() or not cfg_path.is_file():
        return [
            CheckFinding(
                code="precommit_config_missing",
                severity="error",
                path=cfg_label,
                rule="pre-commit",
                message=f"pre-commit config file is missing or unsafe: '{cfg_label}'.",
            )
        ]
    resolved_cfg = cfg_path.resolve()

    exe = _resolve_executable(precommit_bin)
    if exe is None:
        return [
            CheckFinding(
                code="precommit_not_installed",
                severity="error",
                path=str(resolved_cfg),
                rule="pre-commit",
                message=(
                    f"pre_commit_enabled=True, but executable {precommit_bin!r} was not found."
                ),
            )
        ]

    if not _OID_RE.fullmatch(new_oid) or (
        not _is_zero_oid(old_oid) and not _OID_RE.fullmatch(old_oid)
    ):
        return [
            CheckFinding(
                code="precommit_git_error",
                severity="error",
                path=str(resolved_cfg),
                rule="pre-commit",
                message="Invalid git OID supplied to pre-commit runner.",
            )
        ]

    repo_path = Path(repo_dir)
    if not repo_path.exists():
        return [
            CheckFinding(
                code="precommit_git_error",
                severity="error",
                path=str(resolved_cfg),
                rule="pre-commit",
                message=f"Git repository directory does not exist: '{repo_path}'.",
            )
        ]

    bare_env = _bare_read_env(repo_path, git_env)
    try:
        git_dir_proc = _run_git_in_dir(
            repo_path, "rev-parse", "--absolute-git-dir", env=bare_env, timeout=timeout_seconds
        )
        if git_dir_proc.returncode != 0:
            raise RuntimeError(
                f"git rev-parse --absolute-git-dir failed ({git_dir_proc.returncode})"
            )
        resolved_git_dir = Path(git_dir_proc.stdout.strip()).resolve()

        wt_env = _clean_worktree_env(repo_path, resolved_git_dir, git_env)
        with tempfile.TemporaryDirectory(prefix="memfw-precommit-") as tmpdir:
            wt = Path(tmpdir) / "worktree"
            wt.mkdir(parents=True, exist_ok=True)
            init_steps: tuple[tuple[str, ...], ...] = (
                ("init", "-q"),
                ("read-tree", new_oid),
            )
            for git_args in init_steps:
                step = _run_git_in_dir(wt, *git_args, env=wt_env, timeout=timeout_seconds)
                if step.returncode != 0:
                    raise RuntimeError(
                        f"git {' '.join(git_args)} failed (rc={step.returncode})"
                    )

            symlink_path = _find_symlink_in_index(wt, env=wt_env, timeout=timeout_seconds)
            if symlink_path is not None:
                return [
                    CheckFinding(
                        code="precommit_symlink_rejected",
                        severity="error",
                        path=symlink_path,
                        rule="pre-commit",
                        message=(
                            f"Git symlink '{symlink_path}' rejected before pre-commit execution."
                        ),
                    )
                ]

            checkout_steps: tuple[tuple[str, ...], ...] = (
                ("checkout-index", "-a", "-f"),
                ("update-ref", "HEAD", new_oid),
            )
            for git_args in checkout_steps:
                step = _run_git_in_dir(wt, *git_args, env=wt_env, timeout=timeout_seconds)
                if step.returncode != 0:
                    raise RuntimeError(
                        f"git {' '.join(git_args)} failed (rc={step.returncode})"
                    )

            if _path_under_dir(str(resolved_cfg), wt.resolve()):
                return [
                    CheckFinding(
                        code="precommit_config_missing",
                        severity="error",
                        path=cfg_label,
                        rule="pre-commit",
                        message=(
                            "pre-commit config must not reside inside the pushed worktree."
                        ),
                    )
                ]

            try:
                target_args = _precommit_selection_args(
                    wt,
                    resolved_git_dir,
                    old_oid,
                    new_oid,
                    bare_env=bare_env,
                    wt_env=wt_env,
                    timeout=timeout_seconds,
                    refname=refname,
                )
            except _UnsafePrecommitPathError as unsafe_exc:
                return [
                    CheckFinding(
                        code="precommit_unsafe_path",
                        severity="error",
                        path=unsafe_exc.path,
                        rule="pre-commit",
                        message=(
                            f"Path starting with '-' ('{unsafe_exc.path}') rejected before "
                            "pre-commit execution."
                        ),
                    )
                ]
            if target_args is None:
                return []

            cmd = [exe, "run", "--config", str(resolved_cfg), *target_args]
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(wt),
                    env=wt_env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=timeout_seconds,
                    check=False,
                )
            except subprocess.TimeoutExpired:
                return [
                    CheckFinding(
                        code="precommit_timeout",
                        severity="error",
                        path=str(resolved_cfg),
                        rule="pre-commit",
                        message=(
                            f"pre-commit timed out after {timeout_seconds}s for "
                            f"{new_oid[:12]}."
                        ),
                    )
                ]
            except OSError as exc:
                return [
                    CheckFinding(
                        code="precommit_execution_error",
                        severity="error",
                        path=str(resolved_cfg),
                        rule="pre-commit",
                        message=f"Failed to execute pre-commit ({type(exc).__name__}).",
                    )
                ]
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        return [
            CheckFinding(
                code="precommit_git_error",
                severity="error",
                path=str(resolved_cfg),
                rule="pre-commit",
                message=f"Failed to prepare isolated pre-commit worktree ({type(exc).__name__}).",
            )
        ]

    if proc.returncode != 0:
        return [
            CheckFinding(
                code="precommit_failed",
                severity="error",
                path=str(resolved_cfg),
                rule="pre-commit",
                message=(
                    f"pre-commit failed (rc={proc.returncode}) for '{cfg_label}'; "
                    "raw hook output redacted."
                ),
            )
        ]
    return []


def _resolve_cli_bin(raw_bin: str, *, base_dir: Path) -> str:
    if "/" in raw_bin or "\\" in raw_bin:
        candidate = Path(raw_bin)
        return str(candidate if candidate.is_absolute() else (base_dir / candidate).resolve())
    return raw_bin


def _executable_inside_dir(raw_bin: str, *, base_dir: Path) -> bool:
    resolved_exe = _resolve_executable(raw_bin)
    if resolved_exe is not None and _path_under_dir(resolved_exe, base_dir):
        return True
    if "/" in raw_bin or "\\" in raw_bin or os.sep in raw_bin:
        return _path_under_dir(raw_bin, base_dir)
    return False


def _is_safe_cwd_regular_file(
    raw_path: str, *, cwd_resolved: Path
) -> tuple[bool, Path | None, str]:
    if not raw_path or raw_path.startswith("-") or "\x00" in raw_path:
        return False, None, "input path must not be empty, start with '-', or contain NUL"
    file_path = Path(raw_path)
    if file_path.is_symlink():
        return False, None, "input path must not be a symlink"
    # Check each relative/parent component inside cwd for symlinks too.
    probe = file_path if file_path.is_absolute() else (cwd_resolved / file_path)
    for ancestor in (probe, *probe.parents):
        if ancestor == cwd_resolved:
            break
        if ancestor.is_symlink():
            return False, None, "input path traverses a symlink"
    try:
        resolved = probe.resolve()
    except OSError:
        return False, None, "input path could not be resolved"
    if resolved != cwd_resolved and cwd_resolved not in resolved.parents:
        return False, None, "input path escapes working directory"
    if not resolved.is_file():
        return False, None, "input path does not exist or is not a regular file"
    return True, resolved, ""


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint usable as a local ``pre-commit`` hook for Markdown frontmatter."""

    parser = argparse.ArgumentParser(
        prog="memfw.meta.frontmatter_schema",
        description="Validate Markdown YAML frontmatter against memfw Draft 2020-12 JSON Schemas.",
    )
    parser.add_argument("files", nargs="*", help="Markdown file paths to validate.")
    parser.add_argument(
        "--config", type=Path, default=None, help="Optional prereceive JSON config."
    )
    parser.add_argument(
        "--backend",
        choices=ALLOWED_SCHEMA_BACKENDS,
        default=None,
        help="Schema validator backend override.",
    )
    parser.add_argument(
        "--check-jsonschema-bin",
        default=None,
        help="Path or executable name for check-jsonschema.",
    )
    parser.add_argument(
        "--meta-prefix",
        action="append",
        dest="meta_prefixes",
        default=None,
        help="Path prefix treated as meta-rule Markdown (default: meta/).",
    )
    parser.add_argument(
        "--required-key",
        action="append",
        dest="required_keys",
        default=None,
        help="Required non-empty frontmatter key for vault notes (default: id, title).",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    backend: SchemaBackend = "auto"
    check_bin = "check-jsonschema"
    meta_prefixes: tuple[str, ...] = ("meta/",)
    required_keys: tuple[str, ...] = ("id", "title")
    cwd_resolved = Path.cwd().resolve()
    if args.config is not None:
        cfg_path = args.config
        if cfg_path.is_symlink() or not cfg_path.is_file():
            sys.stderr.write(
                f"[frontmatter_config_error] {cfg_path}: config does not exist or is unsafe.\n"
            )
            return 1
        if _path_under_dir(str(cfg_path), cwd_resolved):
            sys.stderr.write(
                f"[frontmatter_config_error] {cfg_path}: config must not reside inside "
                "the working directory.\n"
            )
            return 1
        try:
            loaded = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            sys.stderr.write(
                f"[frontmatter_config_error] {cfg_path}: failed to read JSON config "
                f"({type(exc).__name__}).\n"
            )
            return 1
        if not isinstance(loaded, Mapping):
            sys.stderr.write(
                f"[frontmatter_config_error] {cfg_path}: config JSON must be an object.\n"
            )
            return 1
        if (
            "frontmatter_schema_backend" in loaded
            and loaded["frontmatter_schema_backend"] is not None
        ):
            raw_backend = str(loaded["frontmatter_schema_backend"])
            if raw_backend not in ALLOWED_SCHEMA_BACKENDS:
                sys.stderr.write(
                    f"[frontmatter_config_error] {cfg_path}: unsupported "
                    f"frontmatter_schema_backend {raw_backend!r}.\n"
                )
                return 1
            backend = raw_backend
        if loaded.get("check_jsonschema_bin"):
            check_bin = _resolve_cli_bin(
                str(loaded["check_jsonschema_bin"]), base_dir=cfg_path.resolve().parent
            )
            if _executable_inside_dir(check_bin, base_dir=cwd_resolved):
                sys.stderr.write(
                    f"[frontmatter_config_error] {cfg_path}: check_jsonschema_bin must not "
                    "reside inside the working directory.\n"
                )
                return 1
        if "protected_prefixes" in loaded:
            raw_prefixes = loaded["protected_prefixes"]
            if not isinstance(raw_prefixes, list):
                sys.stderr.write(
                    f"[frontmatter_config_error] {cfg_path}: protected_prefixes must be a list.\n"
                )
                return 1
            meta_prefixes = tuple(str(x) for x in raw_prefixes)
        if "required_frontmatter_keys" in loaded:
            raw_req = loaded["required_frontmatter_keys"]
            if not isinstance(raw_req, list):
                sys.stderr.write(
                    f"[frontmatter_config_error] {cfg_path}: "
                    "required_frontmatter_keys must be a list.\n"
                )
                return 1
            required_keys = tuple(str(x) for x in raw_req)

    if args.backend is not None:
        backend = args.backend
    if args.check_jsonschema_bin is not None:
        check_bin = _resolve_cli_bin(str(args.check_jsonschema_bin), base_dir=cwd_resolved)
        if _executable_inside_dir(check_bin, base_dir=cwd_resolved):
            sys.stderr.write(
                "[frontmatter_config_error] --check-jsonschema-bin must not reside inside "
                "the working directory.\n"
            )
            return 1
    if _executable_inside_dir(check_bin, base_dir=cwd_resolved):
        sys.stderr.write(
            "[frontmatter_config_error] check-jsonschema executable must not reside inside "
            "the working directory.\n"
        )
        return 1
    if args.meta_prefixes:
        meta_prefixes = tuple(args.meta_prefixes)
    if args.required_keys:
        required_keys = tuple(args.required_keys)

    has_error = False
    for raw_path in args.files:
        ok_path, resolved_file, reason = _is_safe_cwd_regular_file(
            raw_path, cwd_resolved=cwd_resolved
        )
        if not ok_path or resolved_file is None:
            sys.stderr.write(f"[frontmatter_unsafe_path] {raw_path}: {reason}.\n")
            has_error = True
            continue
        try:
            content = resolved_file.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            sys.stderr.write(
                f"[frontmatter_read_error] {raw_path}: failed to read file "
                f"({type(exc).__name__}).\n"
            )
            has_error = True
            continue
        rel_label = str(resolved_file.relative_to(cwd_resolved))
        res = validate_frontmatter_with_schema(
            rel_label,
            content,
            required_keys=required_keys,
            meta_prefixes=meta_prefixes,
            backend=backend,
            check_jsonschema_bin=check_bin,
        )
        for finding in res.findings:
            sys.stderr.write(f"[{finding.code}] {finding.path}: {finding.message}\n")
            if finding.severity == "error":
                has_error = True
    return 1 if has_error else 0


__all__ = [
    "ALLOWED_SCHEMA_BACKENDS",
    "META_RULE_SCHEMA",
    "META_RULE_SCHEMA_NAME",
    "VAULT_NOTE_SCHEMA_NAME",
    "ZERO_OID",
    "CheckFinding",
    "FrontmatterKind",
    "FrontmatterValidationResult",
    "SchemaBackend",
    "extract_frontmatter",
    "load_frontmatter_schema",
    "main",
    "render_precommit_config",
    "run_precommit_on_refs",
    "schema_file_path",
    "to_jsonable_frontmatter",
    "validate_frontmatter_with_schema",
]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())

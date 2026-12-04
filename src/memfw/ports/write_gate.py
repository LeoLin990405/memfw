"""Stdlib-only write-gate port and outcome types (M9).

Allows ``L3`` candidate producers (``capture``, ``experience``, ``okf``,
``dream``) and ``memfw.ports.staging`` to enforce or shadow-log writes
through an injected hook from ``L4``/``L5`` without cross-importing
``memfw.meta``.
"""

from __future__ import annotations

import errno
import os
import stat
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final, Literal, Protocol, cast, runtime_checkable

WriteGateMode = Literal["off", "shadow", "enforce"]

WRITE_GATE_MODES: Final[frozenset[str]] = frozenset({"off", "shadow", "enforce"})
WRITE_GATE_ENV: Final[str] = "MEMFW_WRITE_GATE_MODE"
WRITE_GATE_MODE_RANK: Final[dict[WriteGateMode, int]] = {"off": 0, "shadow": 1, "enforce": 2}
_O_NOFOLLOW: Final[int] = getattr(os, "O_NOFOLLOW", 0)
_DEFAULT_HOOK_FACTORY: Callable[[Path | str], WriteGateHook] | None = None


@dataclass(frozen=True, slots=True)
class WriteGateOutcome:
    """Normalized outcome returned by :class:`WriteGateHook`."""

    mode: WriteGateMode
    allowed: bool
    would_reject: bool = False
    would_quarantine: bool = False
    rejected: bool = False
    quarantined: bool = False
    rule: str = ""
    rules: tuple[str, ...] = ()
    quarantine_reasons: tuple[str, ...] = ()
    lint_flags: tuple[str, ...] = ()
    reason: str = ""
    staged_path: str | None = None
    idempotent_reuse: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "allowed": self.allowed,
            "would_reject": self.would_reject,
            "would_quarantine": self.would_quarantine,
            "rejected": self.rejected,
            "quarantined": self.quarantined,
            "rule": self.rule,
            "rules": list(self.rules),
            "quarantine_reasons": list(self.quarantine_reasons),
            "lint_flags": list(self.lint_flags),
            "reason": self.reason,
            "staged_path": self.staged_path,
            "idempotent_reuse": self.idempotent_reuse,
        }


class WriteGateRejectedError(ValueError):
    """Raised when an ``enforce`` write gate hook rejects a candidate write."""

    def __init__(
        self,
        message: str,
        *,
        rule: str = "",
        outcome: WriteGateOutcome | None = None,
    ) -> None:
        super().__init__(message)
        self.rule = rule
        self.outcome = outcome


@runtime_checkable
class WriteGateHook(Protocol):
    """Contract evaluated before candidate persistence across all 6 entry paths."""

    mode: WriteGateMode

    def check_write(
        self,
        vault: Path | str,
        *,
        entry_path: str,
        content: str,
        title: str | None = None,
        tags: Sequence[str] = (),
        related: Sequence[str] = (),
        privacy: str | None = None,
        tenant: str = "",
        proposal_id: str | None = None,
        memory_type: str | None = None,
        epistemic: str | None = None,
        causal: str = "none",
        evidence: Sequence[str] = (),
        kh_refs: Sequence[str] = (),
        source_session: str | None = None,
        source_path: str | None = None,
        links: Sequence[Mapping[str, Any]] = (),
        target_ids: Sequence[str] = (),
        operation: str | None = None,
        source: str | None = None,
        causal_record: Mapping[str, Any] | None = None,
        limitations: Sequence[str] = (),
        experience: Mapping[str, Any] | None = None,
        open_question: Mapping[str, Any] | None = None,
        valid_to: str | None = None,
        evidence_classes: Mapping[str, Any] | None = None,
        extra: Mapping[str, Any] | None = None,
        actor: str | None = None,
        human_decision: bool | None = None,
        previous_causal: str | None = None,
        provenance: str | None = None,
        source_app: str | None = None,
        test_mode: bool | None = None,
        stage_on_quarantine: bool = False,
    ) -> WriteGateOutcome: ...


def parse_write_gate_mode_literal(raw: object) -> WriteGateMode:
    """Validate and normalize ``off | shadow | enforce`` (stdlib-only, fail-closed)."""

    if raw is False:
        return "off"
    if raw is True:
        raise ValueError(
            'write_gate.mode must be one of: off, shadow, enforce '
            '(got boolean true; quote the value in YAML, e.g. "off")'
        )
    if not isinstance(raw, str):
        raise ValueError(
            "write_gate.mode must be one of: off, shadow, enforce "
            "(quote the value in YAML if needed)"
        )
    cleaned = raw.strip().lower()
    if cleaned not in WRITE_GATE_MODES:
        raise ValueError(
            "write_gate.mode must be one of: off, shadow, enforce "
            "(quote the value in YAML if needed)"
        )
    return cast(WriteGateMode, cleaned)


def _strip_yaml_comment(line: str) -> str:
    in_single = False
    in_double = False
    for idx, ch in enumerate(line):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single and (idx == 0 or line[idx - 1] != "\\"):
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            return line[:idx]
    return line


def _unquote_yaml_scalar(raw: str) -> str | bool:
    val = raw.strip()
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        inner = val[1:-1]
        if "\\" in inner:
            raise ValueError("vault.yaml contains escaped string in write_gate.mode")
        return inner
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1].replace("''", "'")
    if val in {"off", "Off", "OFF", "false", "False", "FALSE", "no", "No", "NO"}:
        return False
    if val in {"on", "On", "ON", "true", "True", "TRUE", "yes", "Yes", "YES"}:
        return True
    return val


def _unquote_yaml_key(raw: str) -> str:
    val = raw.strip()
    if len(val) >= 2 and val[0] == '"' and val[-1] == '"':
        inner = val[1:-1]
        if "\\" in inner:
            raise ValueError("vault.yaml contains escaped mapping key")
        return inner
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1].replace("''", "'")
    return val


def _parse_flow_mapping(text: str) -> dict[str, Any]:
    """Minimal strict parser for YAML flow mappings ``{k: v, ...}`` (fails closed)."""

    src = text.strip()
    if not src.startswith("{") or not src.endswith("}"):
        raise ValueError("vault.yaml flow mapping must start with '{' and end with '}'")
    pos = 0
    length = len(src)

    def skip_ws() -> None:
        nonlocal pos
        while pos < length and src[pos] in " \t\r\n":
            pos += 1

    def parse_atom() -> str:
        nonlocal pos
        skip_ws()
        if pos >= length:
            raise ValueError("unexpected end of flow mapping in vault.yaml")
        ch = src[pos]
        if ch == '"':
            end = pos + 1
            while end < length:
                if src[end] == "\\" and end + 1 < length:
                    raise ValueError("vault.yaml contains escaped flow scalar")
                if src[end] == '"':
                    token = src[pos : end + 1]
                    pos = end + 1
                    return token
                end += 1
            raise ValueError("unclosed double quote in vault.yaml")
        if ch == "'":
            end = pos + 1
            while end < length:
                if src[end] == "'" and end + 1 < length and src[end + 1] == "'":
                    end += 2
                    continue
                if src[end] == "'":
                    token = src[pos : end + 1]
                    pos = end + 1
                    return token
                end += 1
            raise ValueError("unclosed single quote in vault.yaml")
        start = pos
        while pos < length and src[pos] not in ",:{}[]\r\n#":
            if src[pos] in "&*":
                raise ValueError("YAML anchors/aliases are forbidden in vault.yaml")
            pos += 1
        token = src[start:pos].strip()
        if not token:
            raise ValueError("empty YAML flow token in vault.yaml")
        return token

    def parse_value() -> Any:
        skip_ws()
        if pos >= length:
            raise ValueError("missing flow value in vault.yaml")
        if src[pos] == "{":
            return parse_dict()
        if src[pos] == "[":
            raise ValueError("unexpected flow sequence for mapping field in vault.yaml")
        return _unquote_yaml_scalar(parse_atom())

    def parse_dict() -> dict[str, Any]:
        nonlocal pos
        skip_ws()
        if pos >= length or src[pos] != "{":
            raise ValueError("expected '{' in vault.yaml")
        pos += 1
        out: dict[str, Any] = {}
        while True:
            skip_ws()
            if pos >= length:
                raise ValueError("unclosed '{' in vault.yaml")
            if src[pos] == "}":
                pos += 1
                return out
            raw_k = parse_atom()
            key_str = _unquote_yaml_key(raw_k)
            skip_ws()
            if pos >= length or src[pos] != ":":
                raise ValueError("expected ':' in vault.yaml flow mapping")
            pos += 1
            out[key_str] = parse_value()
            skip_ws()
            if pos < length and src[pos] == ",":
                pos += 1
                continue
            if pos < length and src[pos] == "}":
                pos += 1
                return out
            raise ValueError("unexpected token in vault.yaml flow mapping")

    parsed = parse_dict()
    skip_ws()
    if pos != length:
        raise ValueError("trailing content after flow mapping in vault.yaml")
    return parsed


def _quote_balance_update(line: str, in_single: bool, in_double: bool) -> tuple[bool, bool, int]:
    """Return updated quote state and net outside-quote curly brace delta."""
    brace_delta = 0
    idx = 0
    length = len(line)
    while idx < length:
        ch = line[idx]
        if in_single:
            if ch == "'" and idx + 1 < length and line[idx + 1] == "'":
                idx += 2
                continue
            if ch == "'":
                in_single = False
        elif in_double:
            if ch == "\\":
                idx += 2
                continue
            if ch == '"':
                in_double = False
        else:
            if ch == "#":
                break
            if ch == "'":
                in_single = True
            elif ch == '"':
                in_double = True
            elif ch == "{":
                brace_delta += 1
            elif ch == "}":
                brace_delta -= 1
            elif ch in "&*":
                raise ValueError("YAML anchors/aliases are not supported without memfw.meta")
            elif ch == "!":
                raise ValueError("YAML explicit tags are not supported without memfw.meta")
        idx += 1
    return in_single, in_double, brace_delta


def _split_yaml_kv(content: str) -> tuple[str, str]:
    in_single = False
    in_double = False
    for idx, ch in enumerate(content):
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single and (idx == 0 or content[idx - 1] != "\\"):
            in_double = not in_double
        elif ch == ":" and not in_single and not in_double:
            if idx + 1 == len(content) or content[idx + 1] in " \t":
                return _unquote_yaml_key(content[:idx]), content[idx + 1 :].strip()
    raise ValueError("unrecognized YAML structure in vault.yaml")


def _extract_mode_from_flow_runtime(rt_map: dict[str, Any]) -> WriteGateMode | None:
    if "write_gate" not in rt_map or rt_map["write_gate"] is None:
        return None
    wg = rt_map["write_gate"]
    if not isinstance(wg, dict):
        raise ValueError("runtime.write_gate in vault.yaml must be a mapping")
    if "mode" not in wg:
        return None
    return parse_write_gate_mode_literal(wg["mode"])


def _read_vault_yaml_mode_stdlib(vault: Path | str) -> WriteGateMode | None:
    """Stdlib-only ``O_NOFOLLOW`` strict conservative extractor for ``runtime.write_gate.mode``."""

    cfg_path = Path(vault).expanduser() / "vault.yaml"
    try:
        fd = os.open(cfg_path, os.O_RDONLY | _O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError("vault.yaml must not be a symlink") from None
        raise ValueError("vault.yaml is unreadable") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("vault.yaml must be a regular file")
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65_536)
            if not chunk:
                break
            total += len(chunk)
            if total > 1_048_576:
                raise ValueError("vault.yaml exceeds 1 MiB")
            chunks.append(chunk)
    finally:
        os.close(fd)
    try:
        text = b"".join(chunks).decode("utf-8").removeprefix("\ufeff")
    except UnicodeDecodeError as exc:
        raise ValueError("vault.yaml is unreadable") from exc

    lines = text.splitlines()
    root_indent: int | None = None
    stack: list[tuple[int, str]] = []
    block_scalar_indent: int | None = None
    in_single = False
    in_double = False
    idx = 0
    while idx < len(lines):
        raw_line = lines[idx]
        idx += 1
        stripped_raw = raw_line.rstrip()
        if not stripped_raw.strip():
            continue
        leading = len(stripped_raw) - len(stripped_raw.lstrip(" \t"))
        if "\t" in stripped_raw[:leading]:
            raise ValueError("tabs are not allowed in vault.yaml indentation")
        if block_scalar_indent is not None:
            if leading > block_scalar_indent:
                continue
            block_scalar_indent = None
        if in_single or in_double:
            in_single, in_double, _ = _quote_balance_update(raw_line, in_single, in_double)
            continue

        cleaned = _strip_yaml_comment(raw_line).rstrip()
        if not cleaned.strip() or cleaned.strip() in {"---", "..."}:
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        content = cleaned.lstrip(" ")

        if content.startswith("{"):
            # Top-level or collected flow mapping: fail closed unless completely parsed.
            flow_buf = [content]
            in_s, in_d, depth = _quote_balance_update(content, False, False)
            while (depth > 0 or in_s or in_d) and idx < len(lines):
                nxt = _strip_yaml_comment(lines[idx]).rstrip()
                idx += 1
                in_s, in_d, dlt = _quote_balance_update(nxt, in_s, in_d)
                depth += dlt
                flow_buf.append(nxt.strip())
            if depth != 0 or in_s or in_d:
                raise ValueError("unclosed YAML flow mapping in vault.yaml")
            root_map = _parse_flow_mapping(" ".join(flow_buf))
            if "runtime" in root_map and root_map["runtime"] is not None:
                if not isinstance(root_map["runtime"], dict):
                    raise ValueError("runtime section in vault.yaml must be a mapping")
                return _extract_mode_from_flow_runtime(root_map["runtime"])
            continue

        if content.startswith("- ") or content == "-":
            if stack and indent <= stack[-1][0]:
                while stack and indent <= stack[-1][0]:
                    stack.pop()
            continue

        if root_indent is None:
            root_indent = indent
        while stack and indent <= stack[-1][0]:
            stack.pop()

        key_name, val_part = _split_yaml_kv(content)
        if key_name == "<<":
            raise ValueError("YAML merge keys are not supported without memfw.meta")

        # Update quote/tag/anchor state for inline scalar or multiline flow value
        if val_part.startswith("{"):
            flow_buf = [val_part]
            in_s, in_d, depth = _quote_balance_update(val_part, False, False)
            while (depth > 0 or in_s or in_d) and idx < len(lines):
                nxt = _strip_yaml_comment(lines[idx]).rstrip()
                idx += 1
                in_s, in_d, dlt = _quote_balance_update(nxt, in_s, in_d)
                depth += dlt
                flow_buf.append(nxt.strip())
            if depth != 0 or in_s or in_d:
                raise ValueError("unclosed YAML flow mapping in vault.yaml")
            parsed_flow = _parse_flow_mapping(" ".join(flow_buf))
            if not stack and indent == root_indent and key_name == "runtime":
                return _extract_mode_from_flow_runtime(parsed_flow)
            if stack == [(root_indent, "runtime")] and key_name == "write_gate":
                return _extract_mode_from_flow_runtime({"write_gate": parsed_flow})
            continue

        is_wg_mode = (
            len(stack) == 2
            and stack[0][1] == "runtime"
            and stack[1][1] == "write_gate"
            and key_name == "mode"
        )
        if val_part in {"|", "|-", "|+", ">", ">-", ">+"}:
            if is_wg_mode:
                return parse_write_gate_mode_literal(None)
            block_scalar_indent = indent
            continue

        if val_part:
            in_single, in_double, _ = _quote_balance_update(val_part, False, False)
            if not stack and indent == root_indent and key_name == "runtime":
                if val_part in {"null", "~"}:
                    return None
                raise ValueError("runtime section in vault.yaml must be a mapping")
            if (
                len(stack) == 1
                and stack[0] == (root_indent, "runtime")
                and key_name == "write_gate"
            ):
                if val_part in {"null", "~"}:
                    return None
                raise ValueError("runtime.write_gate in vault.yaml must be a mapping")
            if is_wg_mode:
                if in_single or in_double:
                    raise ValueError("multiline write_gate.mode is invalid in vault.yaml")
                return parse_write_gate_mode_literal(_unquote_yaml_scalar(val_part))
        else:
            if is_wg_mode:
                return parse_write_gate_mode_literal(None)
            stack.append((indent, key_name))
    return None


def detect_configured_write_gate_mode(
    vault: Path | str | None = None,
    *,
    mode: str | None = None,
    environ: Mapping[str, str] | None = None,
) -> WriteGateMode:
    """Resolve effective mode in pure stdlib, tighten-only: ``max(vault, env, arg)``."""

    candidates: list[WriteGateMode] = ["off"]
    if mode is not None:
        candidates.append(parse_write_gate_mode_literal(mode))
    env = os.environ if environ is None else environ
    env_raw = env.get(WRITE_GATE_ENV)
    if env_raw is not None and env_raw.strip() != "":
        candidates.append(parse_write_gate_mode_literal(env_raw))
    if vault is not None:
        yaml_mode = _read_vault_yaml_mode_stdlib(vault)
        if yaml_mode is not None:
            candidates.append(yaml_mode)
    return max(candidates, key=lambda item: WRITE_GATE_MODE_RANK[item])


def register_default_write_gate_factory(
    factory: Callable[[Path | str], WriteGateHook],
) -> None:
    """Register the L3 default ``WriteGateHook`` builder for ports and subpackages."""

    global _DEFAULT_HOOK_FACTORY
    _DEFAULT_HOOK_FACTORY = factory


def resolve_default_write_gate_hook(vault: Path | str) -> WriteGateHook | None:
    """Return the registered default write-gate hook, or fail closed if unconfigured."""

    if _DEFAULT_HOOK_FACTORY is not None:
        return _DEFAULT_HOOK_FACTORY(vault)
    mode = detect_configured_write_gate_mode(vault)
    if mode in ("enforce", "shadow"):
        raise WriteGateRejectedError(
            f"write gate {mode} is active but no WriteGateHook is registered; "
            "pass write_gate_hook or import memfw.meta",
            rule="write_gate_hook_unconfigured",
        )
    return None


def enforce_outcome_allowed(outcome: WriteGateOutcome) -> None:
    """Raise ``WriteGateRejectedError`` if a custom ``WriteGateHook`` returned rejected."""

    if outcome.rejected or not outcome.allowed:
        rule = outcome.rule or "policy"
        reason = outcome.reason or "write gate rejected candidate"
        raise WriteGateRejectedError(
            f"write gate rejected ({rule}): {reason}",
            rule=rule,
            outcome=outcome,
        )


__all__ = [
    "WRITE_GATE_ENV",
    "WRITE_GATE_MODES",
    "WRITE_GATE_MODE_RANK",
    "WriteGateHook",
    "WriteGateMode",
    "WriteGateOutcome",
    "WriteGateRejectedError",
    "detect_configured_write_gate_mode",
    "enforce_outcome_allowed",
    "parse_write_gate_mode_literal",
    "register_default_write_gate_factory",
    "resolve_default_write_gate_hook",
]

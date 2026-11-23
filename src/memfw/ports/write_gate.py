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

    if isinstance(raw, bool) or not isinstance(raw, str):
        raise ValueError("write_gate.mode must be one of: off, shadow, enforce")
    cleaned = raw.strip().lower()
    if cleaned not in WRITE_GATE_MODES:
        raise ValueError("write_gate.mode must be one of: off, shadow, enforce")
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
        return val[1:-1]
    if len(val) >= 2 and val[0] == "'" and val[-1] == "'":
        return val[1:-1].replace("''", "'")
    low = val.lower()
    if low in {"off", "false", "no", "on", "true", "yes"}:
        return low in {"on", "true", "yes"}
    return val


def _read_vault_yaml_mode_stdlib(vault: Path | str) -> WriteGateMode | None:
    """Stdlib-only ``O_NOFOLLOW`` extraction of ``runtime.write_gate.mode``."""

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
        text = b"".join(chunks).decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("vault.yaml is unreadable") from exc

    runtime_indent: int | None = None
    wg_indent: int | None = None
    for raw_line in text.splitlines():
        stripped_comment = _strip_yaml_comment(raw_line).rstrip()
        if not stripped_comment.strip() or stripped_comment.strip() in {"---", "..."}:
            continue
        indent = len(stripped_comment) - len(stripped_comment.lstrip(" "))
        content = stripped_comment.lstrip(" ")
        if runtime_indent is not None and indent <= runtime_indent:
            runtime_indent = None
            wg_indent = None
        if wg_indent is not None and indent <= wg_indent:
            wg_indent = None
        if ":" not in content:
            continue
        key, _, rest = content.partition(":")
        key_name = key.strip().strip("\"'")
        val_part = rest.strip()
        if runtime_indent is None:
            if indent == 0 and key_name == "runtime":
                if not val_part:
                    runtime_indent = 0
                elif val_part in {"null", "~"}:
                    return None
                elif val_part.startswith("{"):
                    lowered = val_part.lower()
                    if "enforce" in lowered:
                        return "enforce"
                    if "shadow" in lowered:
                        return "shadow"
                else:
                    raise ValueError("runtime section in vault.yaml must be a mapping")
        elif wg_indent is None:
            if key_name == "write_gate":
                if not val_part:
                    wg_indent = indent
                elif val_part in {"null", "~"}:
                    return None
                elif val_part.startswith("{"):
                    lowered = val_part.lower()
                    if "enforce" in lowered:
                        return "enforce"
                    if "shadow" in lowered:
                        return "shadow"
                else:
                    raise ValueError("runtime.write_gate in vault.yaml must be a mapping")
        else:
            if key_name == "mode":
                return parse_write_gate_mode_literal(_unquote_yaml_scalar(val_part))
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
    """Return the registered default write-gate hook, or fail closed under ``enforce``."""

    mode = detect_configured_write_gate_mode(vault)
    if _DEFAULT_HOOK_FACTORY is not None:
        return _DEFAULT_HOOK_FACTORY(vault)
    if mode == "enforce":
        raise WriteGateRejectedError(
            "write gate enforce is active but no WriteGateHook is registered; "
            "pass write_gate_hook or import memfw.meta",
            rule="write_gate_hook_unconfigured",
        )
    return None


__all__ = [
    "WRITE_GATE_ENV",
    "WRITE_GATE_MODES",
    "WRITE_GATE_MODE_RANK",
    "WriteGateHook",
    "WriteGateMode",
    "WriteGateOutcome",
    "WriteGateRejectedError",
    "detect_configured_write_gate_mode",
    "parse_write_gate_mode_literal",
    "register_default_write_gate_factory",
    "resolve_default_write_gate_hook",
]

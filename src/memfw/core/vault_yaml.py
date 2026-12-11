"""Bounded vault YAML snapshots with core integrity errors."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import yaml

from memfw.ports.vault_yaml_io import (
    MAX_VAULT_YAML_BYTES,
    ParsedVaultYaml,
    VaultYamlError,
    VaultYamlGeneration,
    inspect_generation,
    load_config_bytes,
    read_config_bytes,
    read_document,
    unique_loader,
    vault_yaml_generation,
)

from .errors import IntegrityError

UniqueSafeLoader = unique_loader(yaml.SafeLoader, yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG)
#: ``UniqueSafeLoader`` on libyaml's scanner/parser, or ``None`` without libyaml.
#: Callers use it only with ``UniqueSafeLoader`` as the referee on any error.
UniqueCSafeLoader: type[Any] | None = (
    unique_loader(
        cast(Any, yaml.CSafeLoader),
        yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG,
    )
    if getattr(yaml, "__with_libyaml__", False)
    else None
)


class VaultYamlReadError(IntegrityError):
    """A fixed public error with a safe internal read diagnostic.

    ``message`` is ``config_error`` unless the reader refused the document
    for a reason whose text is fixed and safe (alias caps, nesting, recursive
    anchor), e.g. ``bad_option: yaml_alias_expansion_limit``.
    """

    def __init__(self, code: VaultYamlError, message: str = "config_error") -> None:
        super().__init__(message or "config_error")
        self.code = code
        # Fixed reason for surfaces that must not echo the message (the MCP
        # envelope): ``bad_option`` for a reader refusal, else the read code.
        self.reason = "bad_option" if message and message != "config_error" else code


@dataclass(frozen=True, slots=True)
class VaultYamlSnapshot(ParsedVaultYaml):
    """One parsed document or its fixed read diagnostic."""

    vault_root: Path | None = field(default=None, repr=False, compare=False)

    def checked_config(self) -> dict[str, Any] | None:
        """Preserve the distinction between an absent document and a read failure."""
        if self.error_code:
            raise VaultYamlReadError(self.error_code, self.refusal)
        return self.config

    @property
    def mcp(self) -> Mapping[str, Any]:
        value = self.config.get("mcp") if self.config is not None else None
        return value if isinstance(value, Mapping) else {}


def inspect_vault_yaml(root: Path) -> VaultYamlSnapshot:
    generation, error = inspect_generation(root)
    return VaultYamlSnapshot(error_code=error, generation=generation)


def read_vault_yaml_bytes(root: Path) -> bytes | None:
    """Read exact config bytes for transaction backups and hashes."""
    raw, _, error = read_config_bytes(root)
    if error:
        raise VaultYamlReadError(error)
    return raw


def load_vault_yaml_bytes(raw: bytes) -> Any:
    """Parse config bytes held outside ``vault.yaml`` with the ``vault.yaml`` checks.

    Same size bound, duplicate-key loader and fixed public error as
    ``read_vault_yaml``; the document shape is left to the caller.
    """
    if len(raw) > MAX_VAULT_YAML_BYTES:
        raise VaultYamlReadError("config_too_large")
    parsed, error = load_config_bytes(raw, yaml)
    if error:
        raise VaultYamlReadError(error)
    return parsed


def read_vault_yaml(root: Path) -> VaultYamlSnapshot:
    """Read regular UTF-8 YAML with one bounded, no-follow file descriptor."""
    try:
        vault_root = root.expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return VaultYamlSnapshot(error_code="config_unreadable")
    parsed = read_document(vault_root, yaml)
    return VaultYamlSnapshot(
        config=parsed.config,
        error_code=parsed.error_code,
        generation=parsed.generation,
        money_overrides=dict(parsed.money_overrides),
        refusal=parsed.refusal,
        vault_root=vault_root,
    )


__all__ = [
    "MAX_VAULT_YAML_BYTES",
    "UniqueCSafeLoader",
    "UniqueSafeLoader",
    "VaultYamlError",
    "VaultYamlGeneration",
    "VaultYamlReadError",
    "VaultYamlSnapshot",
    "inspect_vault_yaml",
    "load_vault_yaml_bytes",
    "read_vault_yaml",
    "read_vault_yaml_bytes",
    "vault_yaml_generation",
]

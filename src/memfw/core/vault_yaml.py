"""Bounded, duplicate-checked snapshots of the vault configuration."""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal

import yaml

from .errors import IntegrityError

MAX_VAULT_YAML_BYTES: Final = 1_048_576

VaultYamlError = Literal["", "config_too_large", "config_unreadable"]
VaultYamlGeneration = tuple[int, int, int, int, int]


class VaultYamlReadError(IntegrityError):
    """A fixed public error with a safe internal read diagnostic."""

    def __init__(self, code: VaultYamlError) -> None:
        super().__init__("config_error")
        self.code = code


class UniqueSafeLoader(yaml.SafeLoader):
    """YAML SafeLoader rejecting duplicate mapping keys at any nesting depth."""


def _unique_mapping(
    loader: yaml.SafeLoader, node: yaml.nodes.MappingNode, deep: bool = False
) -> dict[Any, Any]:
    loader.flatten_mapping(node)
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        key = loader.construct_object(key_node, deep=deep)
        try:
            exists = key in mapping
        except TypeError as exc:
            raise ValueError("unhashable YAML key") from exc
        if exists:
            raise ValueError("duplicate YAML key")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    return mapping


UniqueSafeLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _unique_mapping)


@dataclass(frozen=True, slots=True)
class VaultYamlSnapshot:
    """One parsed document or its fixed read diagnostic."""

    config: dict[str, Any] | None = field(default=None, repr=False)
    error_code: VaultYamlError = ""
    generation: VaultYamlGeneration | None = None

    def checked_config(self) -> dict[str, Any] | None:
        """Preserve the distinction between an absent document and a read failure."""

        if self.error_code:
            raise VaultYamlReadError(self.error_code)
        return self.config

    @property
    def mcp(self) -> Mapping[str, Any]:
        value = self.config.get("mcp") if self.config is not None else None
        return value if isinstance(value, Mapping) else {}


def vault_yaml_generation(info: os.stat_result) -> VaultYamlGeneration:
    """Identify a file generation without storing its content or path."""

    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size, info.st_ctime_ns


def inspect_vault_yaml(root: Path) -> VaultYamlSnapshot:
    """Check the current generation without following a final-component link."""

    try:
        info = (root / "vault.yaml").lstat()
    except (FileNotFoundError, NotADirectoryError):
        return VaultYamlSnapshot()
    except OSError:
        return VaultYamlSnapshot(error_code="config_unreadable")
    return _file_snapshot(info)


def _file_snapshot(info: os.stat_result) -> VaultYamlSnapshot:
    generation = vault_yaml_generation(info)
    if not stat.S_ISREG(info.st_mode):
        return VaultYamlSnapshot(error_code="config_unreadable", generation=generation)
    if info.st_size > MAX_VAULT_YAML_BYTES:
        return VaultYamlSnapshot(error_code="config_too_large", generation=generation)
    return VaultYamlSnapshot(generation=generation)


def _read_bytes(root: Path) -> tuple[bytes | None, VaultYamlSnapshot]:
    path = Path(root).expanduser() / "vault.yaml"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except (FileNotFoundError, NotADirectoryError):
        return None, VaultYamlSnapshot()
    except (OSError, ValueError):
        return None, VaultYamlSnapshot(error_code="config_unreadable")

    try:
        try:
            observed = _file_snapshot(os.fstat(fd))
            if observed.error_code:
                return None, observed
            raw = bytearray()
            while len(raw) <= MAX_VAULT_YAML_BYTES:
                chunk = os.read(fd, min(65536, MAX_VAULT_YAML_BYTES + 1 - len(raw)))
                if not chunk:
                    break
                raw.extend(chunk)
            if len(raw) > MAX_VAULT_YAML_BYTES:
                return None, VaultYamlSnapshot(error_code="config_too_large")
            if vault_yaml_generation(os.fstat(fd)) != observed.generation:
                return None, VaultYamlSnapshot(error_code="config_unreadable")
        finally:
            os.close(fd)
    except OSError:
        return None, VaultYamlSnapshot(error_code="config_unreadable")
    return bytes(raw), observed


def read_vault_yaml_bytes(root: Path) -> bytes | None:
    """Read exact config bytes for transaction backups and hashes."""
    raw, snapshot = _read_bytes(root)
    if snapshot.error_code:
        raise VaultYamlReadError(snapshot.error_code)
    return raw


def read_vault_yaml(root: Path) -> VaultYamlSnapshot:
    """Read regular UTF-8 YAML with one bounded, no-follow file descriptor."""
    raw, snapshot = _read_bytes(root)
    if raw is None:
        return snapshot

    generation = snapshot.generation
    try:
        parsed = yaml.load(raw.decode("utf-8"), Loader=UniqueSafeLoader)
    except (ValueError, TypeError, RecursionError, yaml.YAMLError):
        return VaultYamlSnapshot(error_code="config_unreadable", generation=generation)
    if parsed is not None and not isinstance(parsed, dict):
        return VaultYamlSnapshot(error_code="config_unreadable", generation=generation)
    return VaultYamlSnapshot(config=parsed, generation=generation)

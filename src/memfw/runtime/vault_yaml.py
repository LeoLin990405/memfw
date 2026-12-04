"""Bounded, duplicate-checked snapshots for Fleet MCP vault configuration."""

from __future__ import annotations

import os
import stat
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal

import yaml

MAX_VAULT_YAML_BYTES: Final = 1_048_576

VaultYamlError = Literal["", "config_too_large", "config_unreadable"]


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
    """A single startup document or its fixed read diagnostic."""

    config: dict[str, Any] | None = field(default=None, repr=False)
    error_code: VaultYamlError = ""
    generation: tuple[int, int, int, int, int] | None = None

    @property
    def mcp(self) -> Mapping[str, Any]:
        value = self.config.get("mcp") if self.config is not None else None
        return value if isinstance(value, Mapping) else {}


def vault_yaml_generation(info: os.stat_result) -> tuple[int, int, int, int, int]:
    """Identify a file generation without storing its content or path."""

    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size, info.st_ctime_ns


def read_vault_yaml(root: Path) -> VaultYamlSnapshot:
    """Read regular UTF-8 YAML with one bounded, no-follow file descriptor."""

    path = Path(root).expanduser() / "vault.yaml"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return VaultYamlSnapshot()
    except (OSError, ValueError):
        return VaultYamlSnapshot(error_code="config_unreadable")

    try:
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode):
                return VaultYamlSnapshot(error_code="config_unreadable")
            if info.st_size > MAX_VAULT_YAML_BYTES:
                return VaultYamlSnapshot(error_code="config_too_large")
            raw = bytearray()
            while len(raw) <= MAX_VAULT_YAML_BYTES:
                chunk = os.read(fd, min(65536, MAX_VAULT_YAML_BYTES + 1 - len(raw)))
                if not chunk:
                    break
                raw.extend(chunk)
            if len(raw) > MAX_VAULT_YAML_BYTES:
                return VaultYamlSnapshot(error_code="config_too_large")
            generation = vault_yaml_generation(info)
            if vault_yaml_generation(os.fstat(fd)) != generation:
                return VaultYamlSnapshot(error_code="config_unreadable")
        finally:
            os.close(fd)
        parsed = yaml.load(raw.decode("utf-8"), Loader=UniqueSafeLoader)
    except (OSError, ValueError, TypeError, RecursionError, yaml.YAMLError):
        return VaultYamlSnapshot(error_code="config_unreadable")

    if parsed is not None and not isinstance(parsed, dict):
        return VaultYamlSnapshot(error_code="config_unreadable")
    return VaultYamlSnapshot(config=parsed, generation=generation)

"""The bounded vault config reader shared by core and standalone adapter wheels.

Callers supply PyYAML, so importing the ports does not require it. Each adapter
wheel packages this module for installations that have only the published ports.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import lru_cache
from pathlib import Path
from typing import Any, Final, Literal, TypeVar, cast

MAX_VAULT_YAML_BYTES: Final = 1_048_576

VaultYamlError = Literal["", "config_too_large", "config_unreadable"]
VaultYamlGeneration = tuple[int, int, int, int, int]
_Loader = TypeVar("_Loader")


def _unique_mapping(loader: Any, node: Any, deep: bool = False) -> dict[Any, Any]:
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


def _config_mapping(loader: Any, node: Any, deep: bool = False) -> dict[Any, Any]:
    if node.id != "mapping":
        raise ValueError("expected a YAML mapping")
    # Merge operates on a source node's pairs, even for a tagged set. Cache
    # those pairs separately from PyYAML's constructed (possibly set) value.
    cache: dict[Any, dict[Any, Any] | None] = vars(loader).setdefault("_vault_mapping_cache", {})
    if node in cache:
        result = cache[node]
        if result is None:
            raise ValueError("recursive YAML merge")
        return result
    cache[node] = None
    defaults: dict[Any, Any] | None = None
    mapping: dict[Any, Any] = {}
    for key_node, value_node in node.value:
        if key_node.tag == "tag:yaml.org,2002:merge":
            if defaults is not None:
                raise ValueError("duplicate YAML key")
            defaults = {}
            bases = value_node.value if value_node.id == "sequence" else [value_node]
            for base in reversed(bases):
                defaults.update(loader.construct_mapping(base, deep=deep))
            continue
        # PyYAML treats the YAML 1.1 value key (=) as a string in mappings.
        key = (
            key_node.value if key_node.tag == "tag:yaml.org,2002:value"
            else loader.construct_object(key_node, deep=deep)
        )
        if key in mapping:
            raise ValueError("duplicate YAML key")
        mapping[key] = loader.construct_object(value_node, deep=deep)
    result = mapping if defaults is None else defaults | mapping
    cache[node] = result
    return result


@lru_cache(maxsize=2)
def unique_loader(
    base: type[_Loader], mapping_tag: str, *, allow_merge_overrides: bool = False,
) -> type[_Loader]:
    """Create the caller's SafeLoader variant with duplicate mapping keys rejected."""

    loader: Any = type("UniqueSafeLoader", (base,), {})
    if allow_merge_overrides:
        # Tagged constructors (e.g. !!set) also call construct_mapping.
        loader.construct_mapping = _config_mapping
        loader.add_constructor(mapping_tag, _config_mapping)
    else:
        loader.add_constructor(mapping_tag, _unique_mapping)
    return cast(type[_Loader], loader)


def vault_yaml_generation(info: os.stat_result) -> VaultYamlGeneration:
    """Identify a file generation without storing its content or path."""

    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size, info.st_ctime_ns


def _replaced_away(after: os.stat_result, path: Path, generation: VaultYamlGeneration) -> bool:
    """The opened fd was unlinked because the path now names another inode.

    ``nlink == 0`` by itself is not that proof. A missing path, a stat error,
    or a path that still names this inode is unclear and must not pass.
    """

    if after.st_nlink != 0:
        return False
    try:
        current = os.lstat(path)
    except OSError:
        return False
    return (current.st_dev, current.st_ino) != (generation[0], generation[1])


def _snapshot_held(
    generation: VaultYamlGeneration,
    after: os.stat_result,
    nbytes: int,
    path: Path,
) -> bool:
    """The bytes are one complete generation of the file that was opened.

    ``os.replace`` unlinks that inode and updates ``st_ctime_ns``. ctime may
    differ only when :func:`_replaced_away` confirms the detach. A same-inode
    rewrite is rejected even when it restores mtime.
    """

    same_generation = (
        stat.S_ISREG(after.st_mode)
        and nbytes == generation[3]
        and after.st_dev == generation[0]
        and after.st_ino == generation[1]
        and after.st_mtime_ns == generation[2]
        and after.st_size == generation[3]
    )
    if not same_generation:
        return False
    if after.st_ctime_ns == generation[4]:
        return True
    return _replaced_away(after, path, generation)


def _inspect(info: os.stat_result) -> tuple[VaultYamlGeneration, VaultYamlError]:
    generation = vault_yaml_generation(info)
    if not stat.S_ISREG(info.st_mode):
        return generation, "config_unreadable"
    if info.st_size > MAX_VAULT_YAML_BYTES:
        return generation, "config_too_large"
    return generation, ""


def inspect_generation(root: Path) -> tuple[VaultYamlGeneration | None, VaultYamlError]:
    """Check the current generation without following a final-component link."""

    try:
        return _inspect((root / "vault.yaml").lstat())
    except (FileNotFoundError, NotADirectoryError):
        return None, ""
    except (OSError, ValueError):
        return None, "config_unreadable"


def read_config_bytes(
    root: Path,
) -> tuple[bytes | None, VaultYamlGeneration | None, VaultYamlError]:
    """Read exact bytes and verify the opened regular file within a fixed buffer."""

    path = root.expanduser() / "vault.yaml"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except (FileNotFoundError, NotADirectoryError):
        return None, None, ""
    except (OSError, ValueError):
        return None, None, "config_unreadable"

    accepted: tuple[bytes, VaultYamlGeneration] | None = None
    try:
        try:
            generation, error = _inspect(os.fstat(fd))
            if error:
                return None, generation, error
            raw = bytearray()
            while len(raw) <= MAX_VAULT_YAML_BYTES:
                chunk = os.read(fd, min(65536, MAX_VAULT_YAML_BYTES + 1 - len(raw)))
                if not chunk:
                    break
                raw.extend(chunk)
            if len(raw) > MAX_VAULT_YAML_BYTES:
                return None, None, "config_too_large"
            after = os.fstat(fd)
            if not _snapshot_held(generation, after, len(raw), path):
                return None, None, "config_unreadable"
            accepted = (bytes(raw), vault_yaml_generation(after))
        finally:
            os.close(fd)
    except OSError:
        return None, None, "config_unreadable"
    if accepted is None:
        return None, None, "config_unreadable"
    return accepted[0], accepted[1], ""


def verify_readable_generation(root: Path) -> tuple[VaultYamlGeneration | None, VaultYamlError]:
    """Verify the content remains readable before reusing a parsed generation."""

    _, generation, error = read_config_bytes(root)
    return generation, error


@dataclass(frozen=True, slots=True)
class ParsedVaultYaml:
    config: dict[str, Any] | None = field(default=None, repr=False)
    error_code: VaultYamlError = ""
    generation: VaultYamlGeneration | None = None


def load_config_bytes(raw: bytes, yaml: Any) -> tuple[Any, VaultYamlError]:
    """Decode and load config bytes with the vault.yaml loader (duplicate keys rejected).

    Returns ``(document, "")`` or ``(None, "config_unreadable")``. The caller
    decides which document shapes it accepts.
    """

    loader = unique_loader(
        yaml.SafeLoader, yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, allow_merge_overrides=True,
    )
    # SafeLoader constructors can raise ordinary Python exceptions as well as
    # YAMLError. Neither their messages nor the input belong in a public error.
    try:
        return yaml.load(raw.decode("utf-8"), Loader=loader), ""
    except Exception:
        return None, "config_unreadable"


def read_document(root: Path, yaml: Any) -> ParsedVaultYaml:
    raw, generation, error = read_config_bytes(root)
    if raw is None:
        return ParsedVaultYaml(error_code=error, generation=generation)
    parsed, error = load_config_bytes(raw, yaml)
    if error:
        return ParsedVaultYaml(error_code=error, generation=generation)
    if parsed is not None and not isinstance(parsed, dict):
        return ParsedVaultYaml(error_code="config_unreadable", generation=generation)
    return ParsedVaultYaml(config=parsed, generation=generation)


@dataclass(frozen=True, slots=True)
class AdapterVaultConfig:
    """The accepted generation and the vault settings bundled adapters use."""

    generation: VaultYamlGeneration | None
    legacy_privacy: str
    vault_id: str | None


class VaultConfigReadError(ValueError):
    def __init__(self, code: VaultYamlError) -> None:
        super().__init__("config_error")
        self.code = code


def adapter_vault_config(
    snapshot: ParsedVaultYaml, legacy_default: Callable[[dict[str, Any] | None], str],
) -> AdapterVaultConfig:
    if snapshot.error_code:
        raise VaultConfigReadError(snapshot.error_code)
    value = snapshot.config.get("vault_id") if snapshot.config else None
    return AdapterVaultConfig(
        snapshot.generation,
        legacy_default(snapshot.config),
        value if isinstance(value, str) else None,
    )


def read_adapter_vault_config(
    root: Path, yaml: Any, legacy_default: Callable[[dict[str, Any] | None], str],
) -> AdapterVaultConfig:
    """Capture one config snapshot for an adapter used outside core recall."""

    return adapter_vault_config(read_document(root, yaml), legacy_default)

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


# Unfolded alias nodes (unfolded count minus unique nodes). A document that
# never reuses a node is not measured. 1_000_000 loads the 4×10 fan-out and a
# 1000-entry merge, and still refuses a 7×10 bomb.
_ALIAS_NODE_CAP: Final = 1_000_000
# Unfolded scalar bytes, counted on the shared graph. The same cap bounds
# ``budget configure --dry-run`` output.
ALIAS_EXPANSION_BYTE_CAP: Final = 8 * 1024 * 1024
_ALIAS_LIMIT_MESSAGE: Final = "bad_option: yaml_alias_expansion_limit"
_NESTING_DEPTH_CAP: Final = 64
_NESTING_LIMIT_MESSAGE: Final = "bad_option: yaml_nesting_too_deep"
# Python recursion while composing or constructing (deep nesting, no alias).
NESTING_REFUSAL: Final = "嵌套过深"
_MERGE_TAG: Final = "tag:yaml.org,2002:merge"
_YAML_NUMBER: Final = frozenset({"tag:yaml.org,2002:float", "tag:yaml.org,2002:int"})
MONEY_REJECT_TOKEN: Final = "bad-float"
_MONEY_KEYS: Final = frozenset({"price_in_per_mtok", "price_out_per_mtok", "max_run_cost_usd"})
_MoneyPairs = list[tuple[Any, Any, bool]]


class VaultYamlLimit(Exception):
    """A vault.yaml refusal whose message is safe to show.

    Alias bombs, deep nesting with aliases, and recursive anchors use this.
    :func:`read_document` turns it into ``config_unreadable`` plus
    ``ParsedVaultYaml.refusal``; core's ``checked_config`` raises the message
    as ``IntegrityError``. A bomb is refused before it is constructed.
    """


@dataclass(frozen=True, slots=True)
class ParsedVaultYaml:
    config: dict[str, Any] | None = field(default=None, repr=False)
    error_code: VaultYamlError = ""
    generation: VaultYamlGeneration | None = None
    # Spellings for the conversation service, from the same bytes as ``config``.
    money_overrides: dict[str, str] = field(default_factory=dict)
    # Safe message of a ``VaultYamlLimit`` (alias caps, nesting, recursive
    # anchor). ``error_code`` is then ``config_unreadable``, so every reader
    # that only checks the code fails closed as for unparsable YAML.
    refusal: str = ""


def _kind(node: Any) -> str:
    return str(getattr(node, "id", ""))


def _guard_alias_expansion(node: Any) -> None:
    """Refuse a recursive anchor, too many unfolded nodes, or too many unfolded bytes.

    The walk is the shared graph. Unique nodes are not charged, and a file
    with no alias is not capped and is not held to the depth limit. Scalar
    bytes are multiplied by how many times the graph reuses them, so a small
    file of long shared strings is refused before it is constructed.
    """

    memo: dict[int, tuple[int, int]] = {}
    stack: set[int] = set()
    reused = False
    max_depth = 1

    def walk(current: Any, depth: int) -> tuple[int, int]:
        nonlocal reused, max_depth
        max_depth = max(max_depth, depth)
        marker = id(current)
        if marker in stack:
            raise VaultYamlLimit("Vault configuration contains a recursive YAML anchor")
        cached = memo.get(marker)
        if cached is not None:
            reused = True
            if depth > _NESTING_DEPTH_CAP:
                raise VaultYamlLimit(_NESTING_LIMIT_MESSAGE)
            return cached
        if depth > _NESTING_DEPTH_CAP and reused:
            raise VaultYamlLimit(_NESTING_LIMIT_MESSAGE)
        stack.add(marker)
        try:
            nodes = 1
            nbytes = 0
            kind = _kind(current)
            if kind == "scalar":
                nbytes = len(str(getattr(current, "value", "")).encode("utf-8"))
            elif kind == "mapping":
                for key_node, value_node in current.value:
                    key_nodes, key_bytes = walk(key_node, depth + 1)
                    value_nodes, value_bytes = walk(value_node, depth + 1)
                    nodes += key_nodes + value_nodes
                    nbytes += key_bytes + value_bytes
            elif kind == "sequence":
                for item in current.value:
                    item_nodes, item_bytes = walk(item, depth + 1)
                    nodes += item_nodes
                    nbytes += item_bytes
            memo[marker] = (nodes, nbytes)
            return nodes, nbytes
        finally:
            stack.remove(marker)

    unfolded_nodes, unfolded_bytes = walk(node, 1)
    if not reused:
        return
    if max_depth > _NESTING_DEPTH_CAP:
        raise VaultYamlLimit(_NESTING_LIMIT_MESSAGE)
    if unfolded_nodes - len(memo) > _ALIAS_NODE_CAP:
        raise VaultYamlLimit(_ALIAS_LIMIT_MESSAGE)
    if unfolded_bytes > ALIAS_EXPANSION_BYTE_CAP:
        raise VaultYamlLimit(_ALIAS_LIMIT_MESSAGE)


def _incoming_counts(node: Any) -> dict[int, int]:
    """How many edges point at each node. A repeated child counts once per use."""

    counts: dict[int, int] = {}
    walked: set[int] = set()

    def bump(child: Any) -> None:
        counts[id(child)] = counts.get(id(child), 0) + 1

    def walk(current: Any) -> None:
        marker = id(current)
        if marker in walked:
            return
        walked.add(marker)
        kind = _kind(current)
        if kind == "mapping":
            for key_node, value_node in current.value:
                bump(key_node)
                bump(value_node)
                walk(key_node)
                walk(value_node)
        elif kind == "sequence":
            for item in current.value:
                bump(item)
                walk(item)

    walk(node)
    return counts


def _merge_pairs(value_node: Any, loader: Any) -> _MoneyPairs:
    if _kind(value_node) == "mapping":
        return _mapping_pairs(value_node, tainted=True, loader=loader)
    if _kind(value_node) != "sequence":
        return []
    parts: list[_MoneyPairs] = []
    for subnode in value_node.value:
        if _kind(subnode) == "mapping":
            parts.append(_mapping_pairs(subnode, tainted=True, loader=loader))
    parts.reverse()
    ordered: _MoneyPairs = []
    for part in parts:
        ordered.extend(part)
    return ordered


def _mapping_pairs(node: Any, *, tainted: bool, loader: Any) -> _MoneyPairs:
    """One mapping, merge keys expanded. Later pairs override earlier ones."""

    merged: _MoneyPairs = []
    own: _MoneyPairs = []
    for key_node, value_node in node.value:
        if _kind(key_node) == "scalar" and key_node.tag == _MERGE_TAG:
            merged.extend(_merge_pairs(value_node, loader))
            continue
        via_alias = (id(node), id(key_node)) in loader.alias_values
        own.append((key_node, value_node, tainted or via_alias))
    return merged + own


def _resolved_items(node: Any, *, tainted: bool, loader: Any) -> dict[str, tuple[Any, bool]]:
    if _kind(node) != "mapping":
        return {}
    found: dict[str, tuple[Any, bool]] = {}
    for key_node, value_node, flag in _mapping_pairs(node, tainted=tainted, loader=loader):
        if _kind(key_node) == "scalar":
            found[str(key_node.value)] = (value_node, flag)
    return found


def _money_overrides(root: Any, loader: Any) -> dict[str, str]:
    """Spellings the conversation service substitutes for constructed money.

    A direct implicit number keeps the scalar text. A merge or alias on the
    path root → conversations → options, a value used from somewhere else, an
    explicit tag (including the non-specific tag ``!``), or an in-place
    ``options`` / ``conversations`` anchor that something else references,
    becomes the refusal token.
    """

    if _kind(root) != "mapping":
        return {}
    incoming = _incoming_counts(root)
    root_items = _resolved_items(root, tainted=False, loader=loader)
    conversations = root_items.get("conversations")
    if conversations is None or _kind(conversations[0]) != "mapping":
        return {}
    section, section_brought = conversations
    section_items = _resolved_items(section, tainted=section_brought, loader=loader)
    options = section_items.get("options")
    if options is None or _kind(options[0]) != "mapping":
        return {}
    options_node, options_brought = options
    option_items = _resolved_items(options_node, tainted=options_brought, loader=loader)
    container_shared = incoming.get(id(section), 0) > 1 or incoming.get(id(options_node), 0) > 1
    overrides: dict[str, str] = {}
    for key in _MONEY_KEYS:
        found = option_items.get(key)
        if found is None:
            continue
        value_node, brought = found
        shared = incoming.get(id(value_node), 0) > 1
        explicit = id(value_node) in loader.explicit_scalars
        if brought or shared or explicit or container_shared:
            overrides[key] = MONEY_REJECT_TOKEN
        elif _kind(value_node) == "scalar" and value_node.tag in _YAML_NUMBER:
            overrides[key] = str(value_node.value)
    return overrides


@lru_cache(maxsize=2)
def _guarded_loader(base: type[Any], mapping_tag: str) -> type[Any]:
    """SafeLoader that records alias edges and explicit tags, and rejects duplicate keys."""

    loader_cls: Any = type("GuardedVaultLoader", (base,), {})

    def compose_node(self: Any, parent: Any, index: Any) -> Any:
        event = self.peek_event()
        if type(event).__name__ == "AliasEvent":
            node = super(loader_cls, self).compose_node(parent, index)
            if parent is not None and index is not None:
                slot = index if isinstance(index, int) else id(index)
                self.alias_values.add((id(parent), slot))
            return node
        # A plain scalar has no event tag. Quotes also have no tag. ``!``,
        # ``!!float`` and any other written tag do, including the non-specific
        # tag whose implicit pair is ``(True, False)`` rather than ``(False, False)``.
        explicit = type(event).__name__ == "ScalarEvent" and getattr(event, "tag", None) is not None
        node = super(loader_cls, self).compose_node(parent, index)
        if explicit and _kind(node) == "scalar":
            self.explicit_scalars.add(id(node))
        return node

    def init(self: Any, stream: Any) -> None:
        base.__init__(self, stream)
        self.alias_values = set()
        self.explicit_scalars = set()

    loader_cls.__init__ = init
    loader_cls.compose_node = compose_node
    loader_cls.construct_mapping = _config_mapping
    loader_cls.add_constructor(mapping_tag, _config_mapping)
    return cast(type[Any], loader_cls)


def parse_vault_text(text: str, yaml: Any) -> tuple[Any, dict[str, str]]:
    """Compose one document, enforce the alias caps, and construct it.

    Money overrides come from that same composed graph. ``VaultYamlLimit`` and
    ``RecursionError`` propagate. Other parser failures propagate too; the
    file reader decides which of them become ``config_unreadable``. The
    document still goes through ``yaml.load``, as in v0.8.1, so any failure
    of the YAML entry point stays confined to parsing.
    """

    loader_cls = _guarded_loader(yaml.SafeLoader, yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG)
    captured: dict[str, dict[str, str]] = {"overrides": {}}

    def get_single_data(self: Any) -> Any:
        node = self.get_single_node()
        if node is None:
            return None
        _guard_alias_expansion(node)
        captured["overrides"] = _money_overrides(node, self)
        return self.construct_document(node)

    call_loader = type(
        "GuardedVaultLoaderCall", (loader_cls,), {"get_single_data": get_single_data}
    )
    parsed = yaml.load(text, Loader=call_loader)
    return parsed, captured["overrides"]


def load_config_bytes(raw: bytes, yaml: Any) -> tuple[Any, VaultYamlError]:
    """Decode and load config bytes with the vault.yaml loader (duplicate keys rejected).

    Returns ``(document, "")`` or ``(None, "config_unreadable")``. The caller
    decides which document shapes it accepts. The alias caps and the nesting
    limit of :func:`parse_vault_text` apply as for ``vault.yaml``; a refusal is
    the same fixed ``config_unreadable`` (``tier_decay`` table files use this).
    """

    # SafeLoader constructors can raise ordinary Python exceptions as well as
    # YAMLError. Neither their messages nor the input belong in a public error.
    try:
        parsed, _overrides = parse_vault_text(raw.decode("utf-8"), yaml)
    except Exception:
        return None, "config_unreadable"
    return parsed, ""


def read_document(root: Path, yaml: Any) -> ParsedVaultYaml:
    raw, generation, error = read_config_bytes(root)
    if raw is None:
        return ParsedVaultYaml(error_code=error, generation=generation)
    # Alias limits and recursion are carried as ``refusal`` with the fixed
    # unreadable code, never raised: callers that only look at the snapshot
    # (the MCP runtime, adapters) keep serving ``config_error`` instead of
    # crashing. Every other constructor or decoder failure is the fixed code
    # alone: its message can echo input.
    try:
        parsed, overrides = parse_vault_text(raw.decode("utf-8"), yaml)
    except VaultYamlLimit as exc:
        return ParsedVaultYaml(
            error_code="config_unreadable", generation=generation, refusal=str(exc)
        )
    except RecursionError:
        return ParsedVaultYaml(
            error_code="config_unreadable", generation=generation, refusal=NESTING_REFUSAL
        )
    except Exception:
        return ParsedVaultYaml(error_code="config_unreadable", generation=generation)
    if parsed is not None and not isinstance(parsed, dict):
        return ParsedVaultYaml(error_code="config_unreadable", generation=generation)
    return ParsedVaultYaml(config=parsed, generation=generation, money_overrides=overrides)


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

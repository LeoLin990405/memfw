"""The one place this adapter takes names from the memfw ports.

Inside a memfw install the names come from ``memfw.ports`` (the same
``Candidate`` class the coordinator validates). Without memfw (the standalone
wheels) they come from the ``memfw-ports`` wheel's ``memfw_ports``. Either way
only L0 port modules are imported: the value types, the privacy rules and the
stdlib-only vault reader of ``reference``; nothing else of memfw.
"""

from __future__ import annotations

try:
    from memfw.ports.privacy import (
        admits,
        effective_level,
        legacy_default_from_config,
        parse_clearance,
    )
    from memfw.ports.reference._vault import MemoryFile, iter_memories, memory_ids, read_memory
    from memfw.ports.registry import AdapterSpec
    from memfw.ports.searchable import (
        SearchableAccountingError,
        is_change_event,
        verify_searchable_accounting,
    )
    from memfw.ports.types import (
        PATH_REF_RE,
        Availability,
        Candidate,
        ProviderUnavailable,
        RecallBudget,
        check_name,
    )
except ModuleNotFoundError:  # the standalone memfw-ports wheel
    from memfw_ports.privacy import (  # type: ignore[no-redef,assignment,import-not-found,unused-ignore]
        admits,
        effective_level,
        legacy_default_from_config,
        parse_clearance,
    )
    from memfw_ports.reference._vault import (  # type: ignore[no-redef,assignment,import-not-found,unused-ignore]
        MemoryFile,
        iter_memories,
        memory_ids,
        read_memory,
    )
    from memfw_ports.registry import AdapterSpec  # type: ignore[no-redef,assignment,import-not-found,unused-ignore]
    from memfw_ports.searchable import (  # type: ignore[no-redef,assignment,import-not-found,unused-ignore]
        SearchableAccountingError,
        is_change_event,
        verify_searchable_accounting,
    )
    from memfw_ports.types import (  # type: ignore[no-redef,assignment,import-not-found,unused-ignore]
        PATH_REF_RE,
        Availability,
        Candidate,
        ProviderUnavailable,
        RecallBudget,
        check_name,
    )

try:
    from memfw.ports.vault_yaml_io import (
        AdapterVaultConfig,
        VaultConfigReadError,
        inspect_generation,
        read_adapter_vault_config,
        read_document,
    )
except ModuleNotFoundError as exc:
    if exc.name not in {"memfw", "memfw.ports", "memfw.ports.vault_yaml_io"}:
        raise
    from ._vault_yaml_io import (  # type: ignore[no-redef,import-not-found,unused-ignore]
        AdapterVaultConfig,
        VaultConfigReadError,
        inspect_generation,
        read_adapter_vault_config,
        read_document,
    )

__all__ = [
    "PATH_REF_RE",
    "AdapterSpec",
    "AdapterVaultConfig",
    "Availability",
    "Candidate",
    "MemoryFile",
    "ProviderUnavailable",
    "RecallBudget",
    "SearchableAccountingError",
    "VaultConfigReadError",
    "admits",
    "check_name",
    "effective_level",
    "inspect_generation",
    "is_change_event",
    "iter_memories",
    "legacy_default_from_config",
    "memory_ids",
    "parse_clearance",
    "read_adapter_vault_config",
    "read_document",
    "read_memory",
    "verify_searchable_accounting",
]

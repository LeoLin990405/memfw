"""The one place this adapter takes names from the memfw ports.

Inside a memfw install the names come from ``memfw.ports`` (the same
``Candidate`` class the coordinator validates). Without memfw (the standalone
wheels) they come from the ``memfw-ports`` wheel's ``memfw_ports``. Either way
only L0 port modules are imported: the value types, the privacy rules, the
registry spec, note chunking and the stdlib-only vault reader of ``reference``.
"""

from __future__ import annotations

try:
    from memfw.ports.note_chunks import chunk_note
    from memfw.ports.privacy import (
        REMOTE_CLEARANCE,
        admits,
        effective_level,
        legacy_default_from_config,
    )
    from memfw.ports.reference._vault import MemoryFile, is_vault, iter_memories
    from memfw.ports.refs import note_ref, parse_note_ref
    from memfw.ports.registry import AdapterSpec
    from memfw.ports.searchable import (
        SearchableAccountingError,
        is_change_event,
        verify_searchable_accounting,
    )
    from memfw.ports.types import (
        MEMORY_ID_RE,
        Availability,
        Candidate,
        ProviderUnavailable,
        RecallBudget,
        check_name,
    )
except ModuleNotFoundError:  # the standalone memfw-ports wheel
    from memfw_ports.note_chunks import chunk_note  # type: ignore[no-redef,unused-ignore]
    from memfw_ports.privacy import (  # type: ignore[no-redef,assignment,unused-ignore]
        REMOTE_CLEARANCE,
        admits,
        effective_level,
        legacy_default_from_config,
    )
    from memfw_ports.reference._vault import (  # type: ignore[no-redef,assignment,unused-ignore]
        MemoryFile,
        is_vault,
        iter_memories,
    )
    from memfw_ports.refs import note_ref, parse_note_ref  # type: ignore[no-redef,unused-ignore]
    from memfw_ports.registry import AdapterSpec  # type: ignore[no-redef,assignment,unused-ignore]
    from memfw_ports.searchable import (  # type: ignore[no-redef,assignment,import-not-found,unused-ignore]
        SearchableAccountingError,
        is_change_event,
        verify_searchable_accounting,
    )
    from memfw_ports.types import (  # type: ignore[no-redef,assignment,unused-ignore]
        MEMORY_ID_RE,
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
        read_adapter_vault_config,
    )
except ModuleNotFoundError as exc:  # the standalone wheel also carries the reader
    if (exc.name or str(exc)) not in {"memfw", "memfw.ports", "memfw.ports.vault_yaml_io"}:
        raise
    try:
        from ._vault_yaml_io import (  # type: ignore[no-redef,assignment,import-not-found,unused-ignore]
            AdapterVaultConfig,
            VaultConfigReadError,
            read_adapter_vault_config,
        )
    except ModuleNotFoundError as missing:
        # The source checkout paired with the ports source has no wheel copy.
        if missing.name != f"{__package__}._vault_yaml_io":
            raise
        from memfw_ports.vault_yaml_io import (  # type: ignore[no-redef,assignment,import-not-found,unused-ignore]
            AdapterVaultConfig,
            VaultConfigReadError,
            read_adapter_vault_config,
        )

__all__ = [
    "MEMORY_ID_RE",
    "REMOTE_CLEARANCE",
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
    "chunk_note",
    "effective_level",
    "is_change_event",
    "is_vault",
    "iter_memories",
    "legacy_default_from_config",
    "note_ref",
    "parse_note_ref",
    "read_adapter_vault_config",
    "verify_searchable_accounting",
]

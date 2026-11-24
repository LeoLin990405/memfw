"""The one place this adapter takes names from the memfw ports.

Inside a memfw install the names come from ``memfw.ports`` (the same
``Candidate`` and ``ProviderUnavailable`` classes the coordinator checks).
Without memfw (the standalone wheels) they come from the ``memfw-ports``
wheel's ``memfw_ports``. Either way only L0 port modules are imported.
"""

from __future__ import annotations

try:
    from memfw.ports.privacy import REMOTE_CLEARANCE, admits, effective_level
    from memfw.ports.registry import AdapterSpec
    from memfw.ports.types import (
        MEMORY_ID_RE,
        PATH_REF_RE,
        Availability,
        Candidate,
        ProviderUnavailable,
        RecallBudget,
        check_name,
    )
except ModuleNotFoundError:  # the standalone memfw-ports wheel
    from memfw_ports.privacy import (  # type: ignore[no-redef,assignment,unused-ignore]
        REMOTE_CLEARANCE,
        admits,
        effective_level,
    )
    from memfw_ports.registry import AdapterSpec  # type: ignore[no-redef,assignment,unused-ignore]
    from memfw_ports.types import (  # type: ignore[no-redef,assignment,unused-ignore]
        MEMORY_ID_RE,
        PATH_REF_RE,
        Availability,
        Candidate,
        ProviderUnavailable,
        RecallBudget,
        check_name,
    )

__all__ = [
    "MEMORY_ID_RE",
    "PATH_REF_RE",
    "REMOTE_CLEARANCE",
    "AdapterSpec",
    "Availability",
    "Candidate",
    "ProviderUnavailable",
    "RecallBudget",
    "admits",
    "check_name",
    "effective_level",
]

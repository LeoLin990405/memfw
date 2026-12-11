"""The one place this adapter takes names from the memfw ports.

Inside a memfw install the names come from ``memfw.ports`` (the same
``Candidate``, ``RecallProvider``, and ``ProviderUnavailable`` classes the
coordinator checks). Without memfw (the standalone wheels) they come from
the ``memfw-ports`` wheel's ``memfw_ports``. Either way only L0 port modules
are imported.
"""

from __future__ import annotations

try:
    from memfw.ports.privacy import REMOTE_CLEARANCE, admits
    from memfw.ports.protocols import RecallProvider
    from memfw.ports.reference.recall import tokenize as ports_tokenize
    from memfw.ports.registry import AdapterSpec
    from memfw.ports.types import (
        Availability,
        Candidate,
        ProviderUnavailable,
        RecallBudget,
        check_name,
    )
except ModuleNotFoundError:  # the standalone memfw-ports wheel
    from memfw_ports.privacy import (  # type: ignore[import-not-found,no-redef,assignment,unused-ignore]
        REMOTE_CLEARANCE,
        admits,
    )
    from memfw_ports.protocols import (  # type: ignore[import-not-found,no-redef,assignment,unused-ignore]
        RecallProvider,
    )
    from memfw_ports.reference.recall import (  # type: ignore[import-not-found,no-redef,assignment,unused-ignore]
        tokenize as ports_tokenize,
    )
    from memfw_ports.registry import (  # type: ignore[import-not-found,no-redef,assignment,unused-ignore]
        AdapterSpec,
    )
    from memfw_ports.types import (  # type: ignore[import-not-found,no-redef,assignment,unused-ignore]
        Availability,
        Candidate,
        ProviderUnavailable,
        RecallBudget,
        check_name,
    )

__all__ = [
    "REMOTE_CLEARANCE",
    "AdapterSpec",
    "Availability",
    "Candidate",
    "ProviderUnavailable",
    "RecallBudget",
    "RecallProvider",
    "admits",
    "check_name",
    "ports_tokenize",
]

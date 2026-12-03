"""memfw-adapter-remote: Tier B remote ``RecallProvider`` (remote-recall-v1).

Off by default until enabled in ``AdaptersConfig`` or ``vault.yaml`` under
``runtime.recall.adapters`` with ``factory: "memfw_adapter_remote:factory"``.
Supports ``memfw-http``, ``qmd-http`` (over loopback ``ssh-tunnel``), and
``ssh-stdin-json`` using Python stdlib transports only.
"""

from __future__ import annotations

from .config import (
    NAME,
    VERSION,
    EmbedderIdentity,
    Settings,
    check_endpoint,
    check_remote_embedder_identity,
    extract_local_embedder_identity,
    is_forbidden_collection,
    is_loopback_host,
    is_tailscale_host,
    unified_embedder_fingerprint,
)
from .notes_gateway import RemoteNotesGateway, notes_gateway_factory
from .provider import SPEC, RemoteRecallProvider, factory

__version__ = VERSION

__all__ = [
    "NAME",
    "SPEC",
    "EmbedderIdentity",
    "RemoteNotesGateway",
    "RemoteRecallProvider",
    "Settings",
    "__version__",
    "check_endpoint",
    "check_remote_embedder_identity",
    "extract_local_embedder_identity",
    "factory",
    "is_forbidden_collection",
    "is_loopback_host",
    "is_tailscale_host",
    "notes_gateway_factory",
    "unified_embedder_fingerprint",
]

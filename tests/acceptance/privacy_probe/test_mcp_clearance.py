"""MCP read-path probes (public ``memfw-mcp`` stdio server).

The MCP server is the agent-facing read surface.  ``MEMFW_MCP_CLEARANCE`` is
its server-wide privacy clearance (docs/cli-mcp-parity.md, ``memory_search``).
"""

from __future__ import annotations

import pytest
from _cases import (
    LOCAL_OR_UNKNOWN_TENANT_EMPTY,
    NOT_PUBLIC_TENANT_EMPTY,
)
from privacy_probe_support import mcp_search_ids
from privacy_probe_support import vault as vault


def test_mcp_public_clearance_returns_only_public(vault):
    """Requirement: catalog-v1 §4; `{public}` clearance excludes shared,
    local-private and unknown.

    Scenario: ``memory_search`` with ``MEMFW_MCP_CLEARANCE=public`` searches a
    vault containing every documented field spelling.  Positive controls
    ``m-public`` and ``m-upper`` must be present; field-level
    local-private/unknown (``m-lp``, ``m-secret``) and shared (``m-fleet``)
    must not be.
    """
    ids = mcp_search_ids(vault, "public")
    assert {"m-public", "m-upper"} <= ids
    assert "m-lp" not in ids
    assert "m-secret" not in ids
    assert "m-fleet" not in ids


def test_mcp_public_clearance_rejects_unknown_privacy_tag_classes(vault):
    """Requirement: catalog-v1 §4 tag classes are literal; unknown never passes.

    Scenario: with a `{public}` clearance no record whose canonical class is
    shared, local-private or unknown may be returned, including the literal
    tag spellings `privacy:PUBLIC`, `privacy:` and `privacy: public`.
    """
    ids = mcp_search_ids(vault, "public")
    leaked = sorted(ids & NOT_PUBLIC_TENANT_EMPTY)
    assert leaked == [], f"public clearance returned non-public ids: {leaked}"


@pytest.mark.parametrize("mode", ["fts", "two_stage"])
def test_mcp_public_shared_rejects_local_and_unknown(vault, mode):
    """Requirement: catalog-v1 §4; local-private and unknown never pass.

    Scenario: with a `{public, shared}` clearance and both FTS and two-stage
    recall, no record whose canonical class is local-private or unknown may
    be returned.
    """
    ids = mcp_search_ids(vault, "public,shared", mode=mode)
    leaked = sorted(ids & LOCAL_OR_UNKNOWN_TENANT_EMPTY)
    assert leaked == [], f"{mode} public,shared returned local/unknown ids: {leaked}"


def test_mcp_public_shared_keeps_shared(vault):
    """Requirement: catalog-v1 §4 public and shared are both below
    local-private; a `{public, shared}` clearance admits both.

    Scenario: shared field and the public+`privacy:shared` tie are returned;
    local-private stays out.
    """
    ids = mcp_search_ids(vault, "public,shared")
    assert {"m-shared", "m-both"} <= ids
    assert "m-lp" not in ids

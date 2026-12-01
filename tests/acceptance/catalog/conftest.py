"""Shared fixtures for the catalog-v1 acceptance suite.

Scope: ``tests/acceptance/catalog/`` only.

The suite is black box: it talks to the published surface of the
``memfw-catalog-contract`` package (``parse_object_ref``,
``normalize_object_ref``, ``admit``, the fingerprint helpers and the record
dataclasses) and to the existing product functions the contract compares
against (``memfw.recall.policy.evaluate``,
``memfw.projection.filter_decision``, ``memfw.projection._skip_reason``).

Nothing here reads a real vault, note tree, conversation store or private
evaluation set: every input is synthetic.
"""

from __future__ import annotations

from typing import Any

import pytest


@pytest.fixture(scope="session")
def catalog() -> Any:
    """The ``memfw_catalog_contract`` package.

    The package arrives with milestone M17.  On a baseline that does not have
    it yet, every test in the suite must *fail* with a readable reason rather
    than be silently skipped: the point of this suite is to show what is not
    there yet.
    """
    try:
        import memfw_catalog_contract
    except ModuleNotFoundError as exc:  # pragma: no cover - baseline situation
        pytest.fail(
            "目录库契约包不可导入："
            f"{exc}。"
            "本提交还没有实现 catalog-v1（里程碑 M17 / 分支 kimi/catalog-contract）。"
        )
    return memfw_catalog_contract


@pytest.fixture(scope="session")
def legacy() -> Any:
    """The existing product functions the contract compares against.

    ``evaluate`` is the recall policy, ``filter_decision`` the projection
    resolver, ``_skip_reason`` the QMD export chain.  They exist on the
    baseline, so the comparison side of every equivalence test is always
    runnable.
    """
    import memfw.projection as projection
    import memfw.recall.policy as policy

    return type(
        "Legacy",
        (),
        {
            "evaluate": staticmethod(policy.evaluate),
            "Verdict": policy.Verdict,
            "FilterPolicy": policy.FilterPolicy,
            "filter_decision": staticmethod(projection.filter_decision),
            "FilterSettings": projection.FilterSettings,
            "skip_reason": staticmethod(projection._skip_reason),
            "ProjectionPolicy": projection.ProjectionPolicy,
            "classify_privacy": staticmethod(projection.classify_privacy),
        },
    )

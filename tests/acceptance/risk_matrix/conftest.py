"""Pytest configuration for the risk-matrix acceptance suite.

Registers the one marker the whole suite uses.  The marker is the contract
between this suite and the matrix reporter (``python -m eval.risk_matrix``,
owned by the developer): every collected test node carries exactly one
``risk_channel`` marker whose value is one of R1, R2, R3, R3b, R4.
"""

from __future__ import annotations


def pytest_configure(config: object) -> None:
    config.addinivalue_line(  # type: ignore[attr-defined]
        "markers",
        "risk_channel(channel): risk-matrix channel this acceptance case belongs "
        "to (R1 | R2 | R3 | R3b | R4); exactly one per test",
    )

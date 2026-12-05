"""Risk matrix report (add-risk-test-matrix).

``python -m eval.risk_matrix`` runs the acceptance suite under
``tests/acceptance/risk_matrix/`` in a child pytest process and sums the
results per channel (R1, R2, R3, R3b, R4). See :mod:`eval.risk_matrix.report`.
Only pytest node ids and counts go into the report, never test data.
"""

from __future__ import annotations

CHANNELS = ("R1", "R2", "R3", "R3b", "R4")

__all__ = ["CHANNELS"]

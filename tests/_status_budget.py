"""A roomy status overview budget for tests whose subject is not the deadline.

``collect_overview`` (src/memfw/runtime/status_overview.py) splits its budget
(``--deadline-ms``, 5000 ms by default) into equal cumulative shares measured
on the real ``time.monotonic()``: memories, the first segment, must finish
within 625 ms with ``--probe`` and within 714 ms without it. The main thread
waits for each segment with ``SimpleQueue.get(timeout=...)``, which counts real
time, so pinning a module clock in a test cannot keep a slow segment inside its
share; only the budget can. On a loaded GitHub runner the real memories
collector once needed more than 625 ms (push run 48544848143): the watch
test's frame read ``memories:deadline`` and the test failed, although it is
about the watch loop.

Tests that run the real collectors and assert anything but the deadline pass
``ROOMY_BUDGET`` on the command line (or ``ROOMY_DEADLINE_MS`` to a direct
call): the CLI's largest budget, so memories gets 7.5 s and every later
segment more. A stall on the runner then no longer changes their result. The
deadline itself stays covered by the tests that set their own short budgets.
"""

from __future__ import annotations

#: The largest ``--deadline-ms`` the CLI accepts (``status_command``).
ROOMY_DEADLINE_MS = 60_000
ROOMY_BUDGET = ("--deadline-ms", str(ROOMY_DEADLINE_MS))

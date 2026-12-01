#!/usr/bin/env python3
"""Run scan-timing tests separately, then run the rest of the full suite."""

from __future__ import annotations

import subprocess
import sys
from collections import Counter

TIMING_NODES = (
    "tests/test_b2_gitleaks_differential.py::"
    "test_scan_text_large_input_linear_performance_and_stopword_trie_equiv",
    "tests/test_b2_gitleaks_differential.py::"
    "test_curl_redos_linear_performance_and_multiline_differential",
    *(
        f"tests/test_history_round3.py::test_glued_prefix_scan_stays_linear[text{index}]"
        for index in range(8)
    ),
)


def _validate_collection(output: str) -> tuple[bool, str]:
    expected = set(TIMING_NODES)
    counts = Counter(
        line.strip() for line in output.splitlines() if line.strip() in expected
    )
    missing = [node for node in TIMING_NODES if counts[node] == 0]
    repeated = [node for node in TIMING_NODES if counts[node] != 1 and node not in missing]
    if missing or repeated:
        details = []
        if missing:
            details.append(f"missing {len(missing)} expected timing nodes")
        if repeated:
            details.append(f"repeated {len(repeated)} expected timing nodes")
        return False, "; ".join(details)
    return True, "10 exact timing nodes collected once"


def _collect_timing_nodes() -> bool:
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q", "--color=no"],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        print(f"pytest collection could not start: {exc}", file=sys.stderr)
        return False
    if result.returncode != 0:
        sys.stdout.write(result.stdout)
        sys.stderr.write(result.stderr)
        print(f"pytest collection failed with exit {result.returncode}", file=sys.stderr)
        return False
    valid, message = _validate_collection(result.stdout)
    if not valid:
        print(f"scan-timing collection failed: {message}", file=sys.stderr)
        return False
    print(message, flush=True)
    return True


def _run_pytest(command: list[str]) -> int:
    try:
        return subprocess.run(command, check=False).returncode
    except OSError as exc:
        print(f"pytest process could not start: {exc}", file=sys.stderr)
        return 127


def main() -> int:
    if not _collect_timing_nodes():
        return 2

    timing_codes = []
    for node in TIMING_NODES:
        print(f"running isolated timing node: {node}", flush=True)
        result_code = _run_pytest(
            [sys.executable, "-m", "pytest", "-q", "--color=no", node]
        )
        timing_codes.append(result_code)
        print(f"isolated timing node exit={result_code}: {node}", flush=True)

    rest_command = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "--color=no",
        *(f"--deselect={node}" for node in TIMING_NODES),
    ]
    print(
        "running full suite with exactly ten isolated timing nodes deselected",
        flush=True,
    )
    rest_code = _run_pytest(rest_command)
    print(f"remaining suite exit={rest_code}", flush=True)

    failures = [code for code in [*timing_codes, rest_code] if code != 0]
    if failures:
        print(f"pytest gate failed with exit codes {failures}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

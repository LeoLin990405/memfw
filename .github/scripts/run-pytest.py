#!/usr/bin/env python3
"""Run the CI pytest gate.

Scan-timing tests run one at a time first, so a busy runner cannot slow them
past their limits. Record-only measurements (they write their numbers down and
assert nothing about speed) run only in the full scope. The rest of the suite
runs in one pytest process and prints its slowest tests.

Scopes:

* ``full`` (the default): every test. CI uses it for the nightly run, manual
  runs and release tags.
* ``pr``: every test except the record-only ones. CI uses it for pull requests
  and pushes to main.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path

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

# The fix-cjk spec says the 10,000-section scale is measured and recorded but is
# not a gate. It is the slowest test in the suite (about 20 minutes on a laptop,
# more on a CI runner), so pull requests skip it.
RECORD_ONLY_NODES = (
    "tests/acceptance/fix-cjk-short-term-scoring/test_latency_gate.py::"
    "test_the_10k_section_latency_is_recorded",
)

# Where the latency suite writes its JSON record when set (see _record_path in
# tests/acceptance/fix-cjk-short-term-scoring/test_latency_gate.py).
LATENCY_RECORD_VAR = "MEMFW_LATENCY_GATE_RECORD"
LATENCY_RECORD_NAME = "cjk-latency-gate.json"

SCOPES = ("full", "pr")
SLOWEST_SHOWN = 25


def _validate_collection(output: str) -> tuple[bool, str]:
    expected = (*TIMING_NODES, *RECORD_ONLY_NODES)
    wanted = set(expected)
    counts = Counter(line.strip() for line in output.splitlines() if line.strip() in wanted)
    missing = [node for node in expected if counts[node] == 0]
    repeated = [node for node in expected if counts[node] > 1]
    if missing or repeated:
        details = []
        if missing:
            details.append(f"missing {len(missing)} expected nodes: {', '.join(missing)}")
        if repeated:
            details.append(f"repeated {len(repeated)} expected nodes: {', '.join(repeated)}")
        return False, "; ".join(details)
    return True, (
        f"{len(TIMING_NODES)} exact timing nodes and {len(RECORD_ONLY_NODES)} record-only "
        "node collected once"
    )


def isolated_command(node: str) -> list[str]:
    """One test in its own pytest process; ``-rP`` keeps a passing test's output."""

    return [sys.executable, "-m", "pytest", "-q", "--color=no", "-rP", node]


def rest_command() -> list[str]:
    """The rest of the suite; the isolated nodes never run twice."""

    return [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "--color=no",
        f"--durations={SLOWEST_SHOWN}",
        *(f"--deselect={node}" for node in (*TIMING_NODES, *RECORD_ONLY_NODES)),
    ]


def record_env(record_dir: Path | None) -> dict[str, str] | None:
    """The environment for a record-only node, or None to inherit it unchanged."""

    if record_dir is None:
        return None
    env = dict(os.environ)
    env[LATENCY_RECORD_VAR] = str(record_dir / LATENCY_RECORD_NAME)
    return env


def _collect_nodes() -> bool:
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
        print(f"isolated-node collection failed: {message}", file=sys.stderr)
        return False
    print(message, flush=True)
    return True


def _run_pytest(command: list[str], env: dict[str, str] | None = None) -> int:
    try:
        return subprocess.run(command, check=False, env=env).returncode
    except OSError as exc:
        print(f"pytest process could not start: {exc}", file=sys.stderr)
        return 127


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--scope",
        choices=SCOPES,
        default="full",
        help="full runs every test; pr skips the record-only measurements",
    )
    parser.add_argument(
        "--record-dir",
        type=Path,
        help="directory the record-only tests write their JSON records to (full scope)",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    print(f"pytest scope: {args.scope}", flush=True)
    if not _collect_nodes():
        return 2

    codes = []
    for node in TIMING_NODES:
        print(f"running isolated timing node: {node}", flush=True)
        result_code = _run_pytest(isolated_command(node))
        codes.append(result_code)
        print(f"isolated timing node exit={result_code}: {node}", flush=True)

    for node in RECORD_ONLY_NODES:
        if args.scope != "full":
            print(f"record-only node not run in the {args.scope} scope: {node}", flush=True)
            continue
        if args.record_dir is not None:
            args.record_dir.mkdir(parents=True, exist_ok=True)
        print(f"running record-only node: {node}", flush=True)
        result_code = _run_pytest(isolated_command(node), env=record_env(args.record_dir))
        codes.append(result_code)
        print(f"record-only node exit={result_code}: {node}", flush=True)

    print(
        f"running the rest of the suite with {len(TIMING_NODES) + len(RECORD_ONLY_NODES)} "
        "isolated nodes deselected",
        flush=True,
    )
    rest_code = _run_pytest(rest_command())
    codes.append(rest_code)
    print(f"remaining suite exit={rest_code}", flush=True)

    failures = [code for code in codes if code != 0]
    if failures:
        print(f"pytest gate failed with exit codes {failures}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Run the CI pytest gate, whole or as one shard of it.

Scan-timing tests run one at a time first, so a busy runner cannot slow them
past their limits. Record-only measurements (they write their numbers down and
assert nothing about speed) run only in the full scope. The rest of the suite
runs in one pytest process and prints its slowest tests.

Scopes:

* ``full`` (the default): every test. CI uses it for the nightly run, manual
  runs and release tags.
* ``pr``: every test except the record-only ones. CI uses it for pull requests
  and pushes to main.

Shards (``--shard I/N``, default ``1/1``): every shard collects the whole suite
and splits its test files into N groups the same way, balanced by
``--durations-file``. Shard I runs group I; shard 1 also runs the isolated
nodes. Each shard checks that its pytest run reported as many tests as the
collection gave its files, and writes a manifest to ``--report-dir`` so the
`checks` job can confirm that the shards together ran the whole suite once.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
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

# Where the latency suite writes its JSON records when set (see _record_path in
# tests/acceptance/fix-cjk-short-term-scoring/test_latency_gate.py). The 10k
# record-only node writes to --record-dir; the 4k gate runs with the rest and
# writes to --report-dir, which CI uploads for every shard, pass or fail.
LATENCY_RECORD_VAR = "MEMFW_LATENCY_GATE_RECORD"
LATENCY_RECORD_NAME = "cjk-latency-gate.json"

SCOPES = ("full", "pr")
SLOWEST_SHOWN = 25
# A file missing from the durations file (a new one) weighs this much per test:
# the suite-wide average when the durations file was first written.
DEFAULT_SECONDS_PER_TEST = 0.25
REST_JUNIT = "junit-rest.xml"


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


def collected_nodes(output: str) -> list[str]:
    """Node ids from ``pytest --collect-only -q``: the lines before the first blank one."""

    nodes = []
    for line in output.splitlines():
        if not line.strip():
            break
        if "::" in line:
            nodes.append(line.strip())
    return nodes


def node_file(node: str) -> str:
    return node.split("::", 1)[0]


def collection_digest(nodes: Iterable[str]) -> str:
    return hashlib.sha256("\n".join(sorted(nodes)).encode("utf-8")).hexdigest()


def isolated_nodes(scope: str) -> tuple[str, ...]:
    """The nodes that run alone, before the rest, in this scope."""

    return (*TIMING_NODES, *RECORD_ONLY_NODES) if scope == "full" else TIMING_NODES


def parse_shard(text: str) -> tuple[int, int]:
    try:
        index_text, total_text = text.split("/")
        index, total = int(index_text), int(total_text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"expected I/N, got {text!r}") from None
    if total < 1 or not 1 <= index <= total:
        raise argparse.ArgumentTypeError(f"shard {text!r} is out of range")
    return index, total


def load_durations(path: Path | None) -> tuple[dict[str, float], dict[str, float]]:
    """(seconds per file, seconds per isolated node); empty when there is no file."""

    if path is None or not path.is_file():
        return {}, {}
    data = json.loads(path.read_text(encoding="utf-8"))
    return dict(data.get("files", {})), dict(data.get("nodes", {}))


def plan_shards(
    nodes: Sequence[str],
    shards: int,
    scope: str,
    file_seconds: Mapping[str, float],
    node_seconds: Mapping[str, float],
) -> list[list[str]]:
    """Split the collected test files into `shards` groups of similar total time.

    Longest file first, each to the group with the least time so far (ties go to
    the lower group). Shard 1 starts with the isolated nodes' time, because it
    runs them. The result depends only on its arguments, so every shard computes
    the same plan.
    """

    per_file = Counter(node_file(node) for node in nodes)
    weights = {
        path: float(file_seconds.get(path, count * DEFAULT_SECONDS_PER_TEST))
        for path, count in per_file.items()
    }
    loads = [0.0] * shards
    loads[0] = sum(float(node_seconds.get(node, 0.0)) for node in isolated_nodes(scope))
    groups: list[list[str]] = [[] for _ in range(shards)]
    for path in sorted(weights, key=lambda item: (-weights[item], item)):
        target = min(range(shards), key=lambda index: (loads[index], index))
        groups[target].append(path)
        loads[target] += weights[path]
    return [sorted(group) for group in groups]


def expected_rest_count(nodes: Sequence[str], files: Iterable[str]) -> int:
    """How many collected tests the rest run of these files must report."""

    chosen = set(files)
    skipped = {*TIMING_NODES, *RECORD_ONLY_NODES}
    return sum(1 for node in nodes if node_file(node) in chosen and node not in skipped)


def junit_counts(path: Path) -> dict[str, int]:
    """Totals of one junit report: tests, failures, errors, skipped."""

    root = ET.parse(path).getroot()
    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    totals = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    for suite in suites:
        for key in totals:
            totals[key] += int(suite.get(key) or 0)
    return totals


def isolated_command(node: str, junit: Path | None = None) -> list[str]:
    """One test in its own pytest process; ``-rP`` keeps a passing test's output."""

    command = [sys.executable, "-m", "pytest", "-q", "--color=no", "-rP", node]
    if junit is not None:
        command += [f"--junitxml={junit}", "-o", "junit_family=xunit1"]
    return command


def rest_command(files: Sequence[str] = (), junit: Path | None = None) -> list[str]:
    """The rest of these files (of the whole suite when none are given).

    The isolated nodes are deselected, so they never run twice. The gate always
    names its files: those that collected at least one test.
    """

    command = [
        sys.executable,
        "-m",
        "pytest",
        "-q",
        "--color=no",
        f"--durations={SLOWEST_SHOWN}",
        *(f"--deselect={node}" for node in (*TIMING_NODES, *RECORD_ONLY_NODES)),
    ]
    if junit is not None:
        command += [f"--junitxml={junit}", "-o", "junit_family=xunit1"]
    return [*command, *files]


def record_env(record_dir: Path | None) -> dict[str, str] | None:
    """The environment that sends latency records to this directory; None inherits it unchanged."""

    if record_dir is None:
        return None
    env = dict(os.environ)
    env[LATENCY_RECORD_VAR] = str(record_dir / LATENCY_RECORD_NAME)
    return env


def _collect() -> str | None:
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "--collect-only", "-q", "--color=no"],
            check=False,
            capture_output=True,
            text=True,
        )
    except OSError as exc:
        print(f"pytest collection could not start: {exc}", file=sys.stderr)
        return None
    if result.returncode != 0:
        sys.stdout.write(result.stdout)
        sys.stderr.write(result.stderr)
        print(f"pytest collection failed with exit {result.returncode}", file=sys.stderr)
        return None
    valid, message = _validate_collection(result.stdout)
    if not valid:
        print(f"isolated-node collection failed: {message}", file=sys.stderr)
        return None
    print(message, flush=True)
    return result.stdout


def _run_pytest(command: list[str], env: dict[str, str] | None = None) -> int:
    try:
        return subprocess.run(command, check=False, env=env).returncode
    except OSError as exc:
        print(f"pytest process could not start: {exc}", file=sys.stderr)
        return 127


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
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
    parser.add_argument(
        "--shard",
        type=parse_shard,
        default=(1, 1),
        metavar="I/N",
        help="run shard I of N (default 1/1: the whole suite)",
    )
    parser.add_argument(
        "--durations-file",
        type=Path,
        help="seconds per test file, to balance the shards (.github/test-durations.json)",
    )
    parser.add_argument(
        "--report-dir",
        type=Path,
        help="where this shard writes its junit reports, latency records and manifest "
        "(default: a temp dir)",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    shard, shards = args.shard
    print(f"pytest scope: {args.scope}; shard {shard}/{shards}", flush=True)
    output = _collect()
    if output is None:
        return 2
    nodes = collected_nodes(output)
    file_seconds, node_seconds = load_durations(args.durations_file)
    plan = plan_shards(nodes, shards, args.scope, file_seconds, node_seconds)
    files = plan[shard - 1]
    report_dir = args.report_dir or Path(tempfile.mkdtemp(prefix="pytest-report-"))
    report_dir.mkdir(parents=True, exist_ok=True)

    codes = []
    here = isolated_nodes(args.scope) if shard == 1 else ()
    if shard == 1:
        for node in RECORD_ONLY_NODES:
            if node not in here:
                print(f"record-only node not run in the {args.scope} scope: {node}", flush=True)
        if args.record_dir is not None and args.scope == "full":
            args.record_dir.mkdir(parents=True, exist_ok=True)
    for number, node in enumerate(here, start=1):
        record_only = node in RECORD_ONLY_NODES
        kind = "record-only" if record_only else "isolated timing"
        print(f"running {kind} node: {node}", flush=True)
        junit = report_dir / f"junit-isolated-{number:02d}.xml"
        env = record_env(args.record_dir) if record_only else None
        result_code = _run_pytest(isolated_command(node, junit), env=env)
        codes.append(result_code)
        print(f"{kind} node exit={result_code}: {node}", flush=True)

    expected = expected_rest_count(nodes, files)
    rest_junit = report_dir / REST_JUNIT
    reported = 0
    if expected:
        print(
            f"running {expected} tests in {len(files)} files "
            f"with {len(TIMING_NODES) + len(RECORD_ONLY_NODES)} isolated nodes deselected",
            flush=True,
        )
        rest_code = _run_pytest(rest_command(files, rest_junit), env=record_env(report_dir))
        codes.append(rest_code)
        print(f"remaining suite exit={rest_code}", flush=True)
        reported = junit_counts(rest_junit)["tests"] if rest_junit.is_file() else -1
    else:
        print("no test files in this shard", flush=True)
    if reported != expected:
        print(
            f"shard {shard}/{shards} reported {reported} tests, the collection gave it {expected}",
            file=sys.stderr,
        )
        codes.append(3)

    manifest = {
        "shard": shard,
        "shards": shards,
        "scope": args.scope,
        "collection_sha256": collection_digest(nodes),
        "collected_tests": len(nodes),
        "collected_files": len({node_file(node) for node in nodes}),
        "files": files,
        "isolated_nodes": list(here),
        "left_out_by_scope": [node for node in RECORD_ONLY_NODES if args.scope != "full"],
        "expected_rest_tests": expected,
        "reported_rest_tests": reported,
        "exit_codes": codes,
    }
    (report_dir / f"shard-{shard}.json").write_text(
        json.dumps(manifest, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )

    failures = [code for code in codes if code != 0]
    if failures:
        print(f"pytest gate failed with exit codes {failures}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

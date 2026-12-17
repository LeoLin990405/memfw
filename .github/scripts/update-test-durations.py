#!/usr/bin/env python3
"""Write .github/test-durations.json from pytest junit XML reports.

The CI pytest shards split the suite by file and balance the files with these
durations. Stale numbers only make the shards uneven; they never change which
tests run. Refresh the file from the `pytest-report-*` artifacts of a recent CI
run (or from a local full run) when the shards drift apart:

    python .github/scripts/update-test-durations.py report1/*.xml report2/*.xml

The isolated nodes (scan-timing and record-only tests, see run-pytest.py) are
recorded one by one under "nodes" and left out of their files' totals, because
they never run with the rest of their file. A node the reports do not time
(the record-only one, after a pr-scope run) keeps its number from the existing
file.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import xml.etree.ElementTree as ET
from collections import defaultdict
from collections.abc import Iterable, Sequence
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_OUTPUT = ROOT / ".github" / "test-durations.json"


def _isolated_nodes() -> tuple[str, ...]:
    spec = importlib.util.spec_from_file_location(
        "ci_run_pytest", Path(__file__).with_name("run-pytest.py")
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return (*module.TIMING_NODES, *module.RECORD_ONLY_NODES)


def testcase_file(case: ET.Element, root: Path = ROOT) -> str | None:
    """The test file of a junit testcase, relative to the repository root.

    xunit1 reports carry a `file` attribute. xunit2 reports only have the dotted
    classname, so the longest dotted prefix that names an existing file wins.
    """

    named = case.get("file")
    if named:
        return Path(named).as_posix()
    parts = (case.get("classname") or "").split(".")
    for end in range(len(parts), 0, -1):
        candidate = "/".join(parts[:end]) + ".py"
        if (root / candidate).is_file():
            return candidate
    return None


def durations(
    reports: Iterable[Path], isolated: Sequence[str], root: Path = ROOT
) -> dict[str, dict[str, float]]:
    files: dict[str, float] = defaultdict(float)
    nodes: dict[str, float] = {}
    wanted = set(isolated)
    for report in reports:
        for case in ET.parse(report).getroot().iter("testcase"):
            path = testcase_file(case, root)
            if path is None:
                continue
            seconds = float(case.get("time") or 0.0)
            node = f"{path}::{case.get('name')}"
            if node in wanted:
                nodes[node] = max(nodes.get(node, 0.0), seconds)
            else:
                files[path] += seconds
    return {
        "files": {path: round(files[path], 1) for path in sorted(files)},
        "nodes": {node: round(nodes[node], 1) for node in sorted(nodes)},
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("reports", nargs="+", type=Path, help="junit XML files")
    parser.add_argument("-o", "--output", type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args(argv)
    data = durations(args.reports, _isolated_nodes())
    if not data["files"]:
        print("no test files found in the reports", file=sys.stderr)
        return 1
    # A pr-scope run never times the record-only nodes: keep their last numbers.
    if args.output.is_file():
        previous = json.loads(args.output.read_text(encoding="utf-8")).get("nodes", {})
        kept = {node: seconds for node, seconds in previous.items() if node not in data["nodes"]}
        data["nodes"] = dict(sorted({**kept, **data["nodes"]}.items()))
    args.output.write_text(json.dumps(data, indent=1, sort_keys=True) + "\n", encoding="utf-8")
    print(
        f"wrote {len(data['files'])} files and {len(data['nodes'])} isolated nodes to {args.output}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

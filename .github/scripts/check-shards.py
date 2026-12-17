#!/usr/bin/env python3
"""The `checks` gate: lint passed, every pytest shard passed, and together the
shards ran the whole collected suite exactly once.

Reads the `pytest-report-*` artifacts (one directory per shard, each with a
`shard-I.json` manifest and junit reports written by run-pytest.py) and the
results of the jobs `checks` depends on (`toJSON(needs)`, in the NEEDS_JSON
environment variable). Prints the summed junit totals either way, so a failed
run still shows what ran.
"""

from __future__ import annotations

import argparse
import json
import os
import xml.etree.ElementTree as ET
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any


def job_problems(needs: Mapping[str, Any]) -> list[str]:
    if not needs:
        return ["no job results to check"]
    return [
        f"job {name} finished with {info.get('result')!r}"
        for name, info in sorted(needs.items())
        if info.get("result") != "success"
    ]


def load_manifests(reports: Path) -> list[dict[str, Any]]:
    return [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(reports.rglob("shard-*.json"))
    ]


def manifest_problems(manifests: Sequence[Mapping[str, Any]], shards: int) -> list[str]:
    problems = []
    seen = sorted(int(manifest["shard"]) for manifest in manifests)
    if seen != list(range(1, shards + 1)):
        problems.append(f"expected manifests of shards 1..{shards}, found {seen}")
    if not manifests:
        return problems
    for key in (
        "shards",
        "scope",
        "collection_sha256",
        "collected_tests",
        "collected_files",
        "left_out_by_scope",
    ):
        values = {json.dumps(manifest[key], sort_keys=True) for manifest in manifests}
        if len(values) != 1:
            problems.append(f"shards disagree on {key}: {sorted(values)}")
    if {int(manifest["shards"]) for manifest in manifests} != {shards}:
        problems.append(f"manifests were not written for {shards} shards")
    owners: dict[str, int] = {}
    for manifest in manifests:
        for path in manifest["files"]:
            if path in owners:
                problems.append(f"{path} ran in shards {owners[path]} and {manifest['shard']}")
            owners[path] = int(manifest["shard"])
    collected_files = int(manifests[0]["collected_files"])
    if len(owners) != collected_files:
        problems.append(f"the shards ran {len(owners)} files, the collection has {collected_files}")
    ran = sum(int(m["expected_rest_tests"]) + len(m["isolated_nodes"]) for m in manifests)
    left_out = len(manifests[0]["left_out_by_scope"])
    collected = int(manifests[0]["collected_tests"])
    if ran + left_out != collected:
        problems.append(
            f"the shards account for {ran} tests (+{left_out} left out by the scope), "
            f"the collection has {collected}"
        )
    for manifest in manifests:
        if manifest["reported_rest_tests"] != manifest["expected_rest_tests"]:
            problems.append(
                f"shard {manifest['shard']} reported {manifest['reported_rest_tests']} tests, "
                f"expected {manifest['expected_rest_tests']}"
            )
    return problems


def junit_totals(reports: Path) -> dict[str, int]:
    totals = {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    for path in sorted(reports.rglob("junit-*.xml")):
        root = ET.parse(path).getroot()
        suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
        for suite in suites:
            for key in totals:
                totals[key] += int(suite.get(key) or 0)
    return totals


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--shards", type=int, required=True)
    parser.add_argument("--reports", type=Path, required=True)
    args = parser.parse_args(argv)

    needs = json.loads(os.environ.get("NEEDS_JSON") or "{}")
    problems = job_problems(needs)
    manifests = load_manifests(args.reports) if args.reports.is_dir() else []
    problems += manifest_problems(manifests, args.shards)

    totals = (
        junit_totals(args.reports)
        if args.reports.is_dir()
        else {"tests": 0, "failures": 0, "errors": 0, "skipped": 0}
    )
    passed = totals["tests"] - totals["failures"] - totals["errors"] - totals["skipped"]
    print(
        f"{len(manifests)} of {args.shards} shard reports; junit totals: {totals['tests']} tests, "
        f"{passed} passed, {totals['failures']} failed, {totals['errors']} errors, "
        f"{totals['skipped']} skipped (xfail counts as skipped, xpass as passed)"
    )
    if manifests:
        first = manifests[0]
        print(
            f"collection: {first['collected_tests']} tests in {first['collected_files']} files, "
            f"scope {first['scope']}"
        )
    for problem in problems:
        print(f"::error::{problem}")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())

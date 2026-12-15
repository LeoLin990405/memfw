"""Delivery gate for the privacy-lineage acceptance suite.

``pytest.mark.xfail(strict=True)`` turns an unexpected *pass* into a failure, but
a node that still fails is reported as XFAIL and the run stays green.  Every node
of this suite that pins behaviour the baseline does not have is marked that way,
so "the delivery implements nothing" and "the delivery implements everything"
look the same in pytest's own summary.  This script reads the junit XML of one or
more runs and fails when a ``privacy-lineage:`` xfail survived.

Usage::

    python3 pl_delivery_gate.py RUN.xml [RUN.xml ...]

Exit status:

* ``0`` -- every run is clean: no ``privacy-lineage:`` xfail survived, no node
  failed for another reason, and the counts add up;
* ``1`` -- something survived or failed; every such node is listed;
* ``2`` -- a run cannot be interpreted (unreadable XML, no test case, or counts
  that do not add up to the number of collected nodes).

An XPASS(strict) node -- a ``privacy-lineage:`` xfail that now passes -- is the
wanted outcome and counts as clean.  Read the XML of a *default* run: with
``--runxfail`` the markers are ignored, so a node that still fails shows up as an
ordinary failure and there is no xfail left to detect.

The script is not collected by pytest (its name does not start with ``test_``);
it is a tool for the delivery run and lives next to the suite so it travels with
it.
"""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path

#: The mandatory prefix of every strict-xfail reason in this suite
#: (``pl_support.XFAIL_REASON_PREFIX``).
PREFIX = "privacy-lineage:"

#: How pytest marks a strict xfail that now passes in a junit failure message.
XPASS_PREFIX = "[XPASS(strict)]"


class Uninterpretable(Exception):
    """A run whose XML does not describe a complete pytest run."""


@dataclass
class Run:
    """What one junit XML file says about one pytest run."""

    path: Path
    collected: int
    counts: dict[str, int] = field(default_factory=dict)
    survivors: list[tuple[str, str]] = field(default_factory=list)
    failures: list[tuple[str, str]] = field(default_factory=list)


def _node_id(case: ET.Element) -> str:
    name = case.get("name", "<unnamed>")
    classname = case.get("classname")
    return f"{classname}::{name}" if classname else name


def _classify(case: ET.Element) -> tuple[str, str]:
    """``(kind, message)`` of one test case.

    ``kind`` is one of ``passed``, ``failed``, ``xpassed``, ``errored``,
    ``skipped`` and ``xfailed``.
    """
    for child in case:
        if child.tag == "failure":
            message = child.get("message", "")
            if message.startswith(XPASS_PREFIX):
                return "xpassed", message
            return "failed", message
        if child.tag == "error":
            return "errored", child.get("message", "")
        if child.tag == "skipped":
            message = child.get("message", "")
            if child.get("type") == "pytest.xfail":
                return "xfailed", message
            return "skipped", message
    return "passed", ""


def read_run(path: Path) -> Run:
    """Parse one junit XML file and check that its counts describe the run."""
    try:
        root = ET.parse(path).getroot()
    except ET.ParseError as exc:
        raise Uninterpretable(f"not readable as XML: {exc}") from exc

    suites = [root] if root.tag == "testsuite" else list(root.iter("testsuite"))
    if not suites:
        raise Uninterpretable("no <testsuite> element")

    run = Run(path=path, collected=0)
    for suite in suites:
        for case in suite.findall("testcase"):
            kind, message = _classify(case)
            run.counts[kind] = run.counts.get(kind, 0) + 1
            run.collected += 1
            node = _node_id(case)
            if kind == "xfailed" and PREFIX in message:
                run.survivors.append((node, message))
            elif kind in {"failed", "errored"}:
                run.failures.append((node, message))
    if run.collected == 0:
        raise Uninterpretable("no <testcase> element")

    declared = sum(int(suite.get("tests", "0")) for suite in suites)
    if declared != run.collected:
        raise Uninterpretable(
            f"the testsuite attributes declare {declared} tests, "
            f"the file holds {run.collected} test cases"
        )
    expected = {
        "failures": run.counts.get("failed", 0) + run.counts.get("xpassed", 0),
        "errors": run.counts.get("errored", 0),
        "skipped": run.counts.get("skipped", 0) + run.counts.get("xfailed", 0),
    }
    for attribute, value in expected.items():
        declared_value = sum(int(suite.get(attribute, "0")) for suite in suites)
        if declared_value != value:
            raise Uninterpretable(
                f"the testsuite attributes declare {declared_value} {attribute}, "
                f"the test cases show {value}"
            )
    return run


def _summary(run: Run) -> str:
    counts = run.counts
    return (
        f"{run.path}: collected={run.collected} "
        f"passed={counts.get('passed', 0)} "
        f"xpassed={counts.get('xpassed', 0)} "
        f"failed={counts.get('failed', 0)} "
        f"skipped={counts.get('skipped', 0)} "
        f"xfailed={counts.get('xfailed', 0)}"
    )


def main(argv: list[str]) -> int:
    if not argv:
        print("usage: pl_delivery_gate.py RUN.xml [RUN.xml ...]", file=sys.stderr)
        return 2

    runs: list[Run] = []
    for arg in argv:
        try:
            runs.append(read_run(Path(arg)))
        except (OSError, Uninterpretable) as exc:
            print(f"pl_delivery_gate: {arg}: {exc}", file=sys.stderr)
            return 2

    for run in runs:
        print(_summary(run))

    unclean = False
    for run in runs:
        if run.failures:
            unclean = True
            print(f"\n{run.path}: {len(run.failures)} node(s) failed for another reason:")
            for node, message in run.failures:
                first = message.splitlines()[0] if message else ""
                print(f"  {node}\n      {first}")
        if run.survivors:
            unclean = True
            print(f"\n{run.path}: {len(run.survivors)} privacy-lineage xfail(s) survived:")
            for node, message in run.survivors:
                print(f"  {node}\n      {message}")
    if unclean:
        return 1
    print("\nno privacy-lineage xfail survived and no node failed: the run is clean")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

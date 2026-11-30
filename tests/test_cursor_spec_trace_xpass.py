"""Unit tests: JUnit XPASS(strict) must map to xpassed, not failed."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "memfw-spec-trace"


def _run(root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root), *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=False,
    )


def _tree(root: Path) -> None:
    spec = root / "openspec/specs/recall/spec.md"
    spec.parent.mkdir(parents=True, exist_ok=True)
    spec.write_text(
        """
### Requirement: Remember
#### Scenario: exact
#### Scenario: soft
#### Scenario: xfail
#### Scenario: boom
""",
        encoding="utf-8",
    )
    test = root / "tests/acceptance/suite/test_cov.py"
    test.parent.mkdir(parents=True, exist_ok=True)
    test.write_text(
        '''
def test_strict_xpass():
    """
    Requirement: Remember
    Scenario: exact
    """

def test_soft_xpass():
    """
    Requirement: Remember
    Scenario: soft
    """

def test_xfail():
    """
    Requirement: Remember
    Scenario: xfail
    """

def test_real_fail():
    """
    Requirement: Remember
    Scenario: boom
    """
''',
        encoding="utf-8",
    )


def test_junit_xpass_strict_and_neighbors(tmp_path: Path) -> None:
    """Cover XPASS(strict), ordinary xpass, xfail, and a real failure."""
    _tree(tmp_path)
    junit = tmp_path / "junit.xml"
    # pytest --junitxml emits strict XPASS as <failure message="[XPASS(strict)] ...">
    # non-strict xpass as <skipped message="xfail-marked test passes unexpectedly">
    junit.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<testsuite>
  <testcase classname="tests.acceptance.suite.test_cov" name="test_strict_xpass">
    <failure message="[XPASS(strict)] synthetic xpass">assert True</failure>
  </testcase>
  <testcase classname="tests.acceptance.suite.test_cov" name="test_soft_xpass">
    <skipped message="xfail-marked test passes unexpectedly"/>
  </testcase>
  <testcase classname="tests.acceptance.suite.test_cov" name="test_xfail">
    <skipped type="pytest.xfail" message="synthetic xfail"/>
  </testcase>
  <testcase classname="tests.acceptance.suite.test_cov" name="test_real_fail">
    <failure message="assert False">assert False</failure>
  </testcase>
</testsuite>
""",
        encoding="utf-8",
    )
    proc = _run(tmp_path, "--junit", "junit.xml")
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)

    def outcome(scenario: str) -> str:
        row = next(r for r in report["scenarios"] if r["id"] == f"recall/Remember/{scenario}")
        return row["tests"][0]["outcome"]

    assert outcome("exact") == "xpassed"
    assert outcome("soft") == "xpassed"
    assert outcome("xfail") == "xfailed"
    assert outcome("boom") == "failed"

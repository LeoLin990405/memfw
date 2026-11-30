"""Unit tests for scripts/memfw-spec-trace. Fixtures are synthetic."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / "scripts" / "memfw-spec-trace"


def _run(root: Path, *args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root), *args],
        cwd=cwd or root,
        capture_output=True,
        text=True,
        check=False,
    )


def _spec(path: Path, body: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _tree(root: Path) -> None:
    _spec(
        root / "openspec/specs/recall/spec.md",
        """
### Requirement: Remember
#### Scenario: exact
#### Scenario: alias
""",
    )
    _spec(
        root / "openspec/changes/x/specs/recall/spec.md",
        """
### Requirement: Extra
#### Scenario: added
""",
    )
    _spec(
        root / "openspec/changes/archive/old/specs/recall/spec.md",
        """
### Requirement: Old
#### Scenario: gone
""",
    )
    test = root / "tests/acceptance/suite/test_cov.py"
    test.parent.mkdir(parents=True, exist_ok=True)
    test.write_text(
        '''
raise RuntimeError("must not import")

def test_links():
    """
    Requirement: Remember
    Scenario: exact
    """

def test_two():
    """
    Requirement: Extra
    Scenario: added
    Scenario: also-missing
    """

def test_dangling():
    """
    Requirement: Nope
    Scenario: Missing
    """
''',
        encoding="utf-8",
    )


def test_script_collects_living_and_change_and_skips_archive(tmp_path: Path) -> None:
    _tree(tmp_path)
    proc = _run(tmp_path)
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    ids = {row["id"] for row in report["scenarios"]}
    assert ids == {
        "recall/Remember/exact",
        "recall/Remember/alias",
        "recall/Extra/added",
    }
    sources = {row["id"]: row["source"] for row in report["scenarios"]}
    assert sources["recall/Remember/exact"] == "openspec/specs/recall/spec.md"
    assert sources["recall/Extra/added"] == "openspec/changes/x/specs/recall/spec.md"
    assert "gone" not in proc.stdout
    exact = next(row for row in report["scenarios"] if row["id"] == "recall/Remember/exact")
    assert exact["tests"] == [
        {"file": "tests/acceptance/suite/test_cov.py", "function": "test_links"}
    ]
    assert "recall/Remember/alias" in report["uncovered"]
    dangling = report["dangling"]
    assert {"file": "tests/acceptance/suite/test_cov.py", "function": "test_dangling"} in [
        {"file": item["file"], "function": item["function"]} for item in dangling
    ]
    assert any(
        item["function"] == "test_two" and item["scenario"] == "also-missing"
        for item in dangling
    )


def test_junit_attaches_failed_and_missing(tmp_path: Path) -> None:
    _tree(tmp_path)
    junit = tmp_path / "junit.xml"
    junit.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<testsuite>
  <testcase classname="tests.acceptance.suite.test_cov" name="test_links">
    <failure message="no"/>
  </testcase>
  <testcase classname="tests.acceptance.suite.test_cov.Nested" name="test_two[param]">
    <skipped type="pytest.xfail" message="later"/>
  </testcase>
</testsuite>
""",
        encoding="utf-8",
    )
    proc = _run(tmp_path, "--junit", "junit.xml")
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    exact = next(row for row in report["scenarios"] if row["id"] == "recall/Remember/exact")
    assert exact["tests"][0]["outcome"] == "failed"
    added = next(row for row in report["scenarios"] if row["id"] == "recall/Extra/added")
    assert added["tests"][0]["outcome"] == "xfailed"
    dangling = next(item for item in report["dangling"] if item["function"] == "test_dangling")
    assert dangling["outcome"] == "missing"


def test_xpass_is_not_classified_as_xfail(tmp_path: Path) -> None:
    _tree(tmp_path)
    junit = tmp_path / "junit.xml"
    junit.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<testsuite>
  <testcase classname="tests.acceptance.suite.test_cov" name="test_links">
    <skipped message="xfail-marked test passes unexpectedly"/>
  </testcase>
</testsuite>
""",
        encoding="utf-8",
    )
    proc = _run(tmp_path, "--junit", str(junit))
    report = json.loads(proc.stdout)
    exact = next(row for row in report["scenarios"] if row["id"] == "recall/Remember/exact")
    assert exact["tests"][0]["outcome"] == "xpassed"


def test_manifest_detects_modified_and_unlisted(tmp_path: Path) -> None:
    _tree(tmp_path)
    suite = tmp_path / "tests/acceptance/suite"
    target = suite / "test_cov.py"
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    manifest = suite / "MANIFEST.sha256"
    manifest.write_text(f"{digest}  test_cov.py\n", encoding="utf-8")
    target.write_text(target.read_text(encoding="utf-8") + "\n# edited\n", encoding="utf-8")
    (suite / "test_new.py").write_text("def test_new():\n    pass\n", encoding="utf-8")
    proc = _run(tmp_path, "--check-manifest")
    assert proc.returncode == 1
    report = json.loads(proc.stdout)
    assert "tests/acceptance/suite/test_cov.py" in report["manifest"]["modified"]
    assert "tests/acceptance/suite/test_new.py" in report["manifest"]["unlisted"]


def test_strict_exits_1_and_paths_stay_relative(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    _tree(root)
    work = tmp_path / "elsewhere"
    work.mkdir()
    out = work / "report.json"
    markdown = work / "report.md"
    proc = _run(
        root,
        "--strict",
        "--out",
        str(out),
        "--markdown",
        str(markdown),
        cwd=work,
    )
    assert proc.returncode == 1, proc.stderr
    text = (
        out.read_text(encoding="utf-8")
        + markdown.read_text(encoding="utf-8")
        + proc.stdout
        + proc.stderr
    )
    assert str(root) not in text
    assert json.loads(out.read_text(encoding="utf-8"))["uncovered"]
    assert proc.stdout.strip() == ""


def test_repo_relative_manifest_detects_a_real_change(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    suite = root / "tests/acceptance/suite"
    suite.mkdir(parents=True)
    target = suite / "test_boom.py"
    target.write_text("def test_boom():\n    pass\n", encoding="utf-8")
    digest = hashlib.sha256(target.read_bytes()).hexdigest()
    listed = "tests/acceptance/suite/test_boom.py"
    (suite / "MANIFEST.sha256").write_text(f"{digest}  {listed}\n", encoding="utf-8")
    proc = _run(root, "--check-manifest")
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    assert report["manifest"] == {"missing": [], "modified": [], "unlisted": []}
    target.write_text(target.read_text(encoding="utf-8") + "# changed\n", encoding="utf-8")
    proc = _run(root, "--check-manifest")
    assert proc.returncode == 1
    report = json.loads(proc.stdout)
    assert report["manifest"]["modified"] == [listed]
    assert str(root) not in proc.stdout


def test_outside_symlink_is_a_manifest_failure(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    suite = root / "tests/acceptance/suite"
    suite.mkdir(parents=True)
    ok = suite / "test_ok.py"
    ok.write_text("def test_ok():\n    pass\n", encoding="utf-8")
    digest = hashlib.sha256(ok.read_bytes()).hexdigest()
    outside = tmp_path / "outside.txt"
    outside.write_text("different bytes\n", encoding="utf-8")
    ok.unlink()
    ok.symlink_to(outside)
    link = suite / "escape_link"
    link.symlink_to("/etc/hosts")
    (suite / "MANIFEST.sha256").write_text(
        f"{digest}  test_ok.py\n{'0' * 64}  escape_link\n",
        encoding="utf-8",
    )
    proc = _run(root, "--check-manifest")
    assert proc.returncode == 1, proc.stderr
    report = json.loads(proc.stdout)
    assert "tests/acceptance/suite/test_ok.py" in report["manifest"]["modified"]
    assert "tests/acceptance/suite/escape_link" in report["manifest"]["modified"]
    text = proc.stdout + proc.stderr
    assert "/etc/hosts" not in text
    assert str(outside) not in text
    assert str(root) not in text


def test_junit_file_outside_root_uses_classname(tmp_path: Path) -> None:
    _tree(tmp_path)
    junit = tmp_path / "junit.xml"
    junit.write_text(
        """<?xml version="1.0" encoding="utf-8"?>
<testsuite>
  <testcase classname="tests.acceptance.suite.test_cov" name="test_links" file="/etc/hosts">
    <failure message="no"/>
  </testcase>
</testsuite>
""",
        encoding="utf-8",
    )
    proc = _run(tmp_path, "--junit", "junit.xml")
    assert proc.returncode == 0, proc.stderr
    report = json.loads(proc.stdout)
    exact = next(row for row in report["scenarios"] if row["id"] == "recall/Remember/exact")
    assert exact["tests"][0]["outcome"] == "failed"
    assert "/etc/hosts" not in proc.stdout


def test_usage_error_exits_2(tmp_path: Path) -> None:
    proc = _run(tmp_path, "--junit", "missing.xml")
    assert proc.returncode == 2
    assert "junit is not a file" in proc.stderr
    assert "can't open file" not in proc.stderr
    assert str(tmp_path) not in proc.stderr
    assert str(tmp_path) not in proc.stdout

"""Static floor assertions for security-driven dependency upgrades."""

from __future__ import annotations

import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
NAME_RE = re.compile(r"^([A-Za-z0-9_.-]+)\s*(.*)$")
SPEC_FLOOR_RE = re.compile(r"^>=\s*(\d+)\.(\d+)\.(\d+)$")


def _parse_triplet(text: str) -> tuple[int, int, int]:
    match = SEMVER_RE.fullmatch(text.strip())
    assert match is not None, f"Expected X.Y.Z version string, got {text!r}"
    return int(match.group(1)), int(match.group(2)), int(match.group(3))


def _assert_floor_specifier(specifier: str, context: str) -> None:
    clauses = [part.strip() for part in specifier.split(",") if part.strip()]
    floors = [m for clause in clauses if (m := SPEC_FLOOR_RE.fullmatch(clause)) is not None]
    assert len(floors) == 1, f"Expected single >=X.Y.Z floor in {context}: {specifier!r}"
    floor = tuple(int(part) for part in floors[0].groups())
    assert (4, 3, 0) <= floor < (5, 0, 0), f"{context} floor {floor} outside [4.3.0, 5.0.0)"


def test_uv_lock_filelock_version_meets_floor() -> None:
    lock = tomllib.loads((ROOT / "uv.lock").read_text(encoding="utf-8"))
    entries = [pkg for pkg in lock["package"] if pkg["name"] == "filelock"]
    assert len(entries) == 1, f"Expected single filelock entry in uv.lock, got {len(entries)}"
    version = _parse_triplet(entries[0]["version"])
    assert (4, 3, 0) <= version < (5, 0, 0), f"Locked filelock {version} outside [4.3.0, 5.0.0)"

    memfw_entries = [pkg for pkg in lock["package"] if pkg["name"] == "memfw"]
    assert len(memfw_entries) == 1
    req_dist = memfw_entries[0]["metadata"]["requires-dist"]
    filelock_reqs = [item for item in req_dist if item["name"] == "filelock"]
    assert len(filelock_reqs) == 1, filelock_reqs
    _assert_floor_specifier(filelock_reqs[0]["specifier"], "uv.lock memfw requires-dist")


def test_pyproject_filelock_floor() -> None:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = project["project"]["dependencies"]
    filelock_specs: list[str] = []
    for dep in deps:
        req = dep.split(";", 1)[0].strip()
        match = NAME_RE.fullmatch(req)
        if match is not None and match.group(1).lower() == "filelock":
            filelock_specs.append(match.group(2).strip())
    assert len(filelock_specs) == 1, deps
    _assert_floor_specifier(filelock_specs[0], "pyproject.toml project.dependencies")

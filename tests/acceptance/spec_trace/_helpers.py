"""Black-box helpers for `scripts/memfw-spec-trace` acceptance tests.

Built strictly from `openspec/changes/add-spec-trace/specs/spec-trace/spec.md`
without reading any implementation source code. All synthetic repos live in
pytest's `tmp_path`, and every subprocess call clears proxy env vars and
isolates `HOME`.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[3]
SCRIPT_PATH = REPO_ROOT / "scripts" / "memfw-spec-trace"

PROXY_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "http_proxy",
    "https_proxy",
    "ALL_PROXY",
    "all_proxy",
    "NO_PROXY",
    "no_proxy",
)


def clean_env(home: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in PROXY_VARS}
    env["HOME"] = str(home)
    return env


class SpecTraceMissingError(RuntimeError):
    """Raised when `scripts/memfw-spec-trace` is absent on the commit under test.

    Inherits from `RuntimeError` (not `AssertionError`) so even tests marked
    `@pytest.mark.xfail(strict=True, raises=AssertionError)` report clean
    `FAILED` (never `xfailed`) on baseline commits where the command does not exist.
    """


def run_trace(
    args: Sequence[str],
    *,
    cwd: Path,
    home: Path,
    direct: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Invoke `scripts/memfw-spec-trace` as a black-box subprocess.

    Raises `SpecTraceMissingError` when the script does not exist so baseline
    commits produce clean pytest `FAILED` across every test.
    """
    if not SCRIPT_PATH.is_file():
        raise SpecTraceMissingError(
            f"public entrypoint missing: {SCRIPT_PATH} does not exist on this commit"
        )
    if direct:
        assert os.access(SCRIPT_PATH, os.X_OK), (
            f"public entrypoint is not executable: {SCRIPT_PATH}"
        )
        cmd = [str(SCRIPT_PATH), *args]
    else:
        cmd = [sys.executable, str(SCRIPT_PATH), *args]
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        env=clean_env(home),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def parse_json_stdout(proc: subprocess.CompletedProcess[str]) -> dict[str, Any]:
    """Parse stdout as a JSON object with informative failure diagnostics."""
    try:
        data = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise AssertionError(
            f"stdout is not valid JSON (rc={proc.returncode}): {exc}\n"
            f"stdout={proc.stdout[:600]!r}\nstderr={proc.stderr[:600]!r}"
        ) from exc
    assert isinstance(data, dict), (
        f"expected top-level JSON object, got {type(data).__name__}: {data!r}"
    )
    return data


def write_text(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def write_manifest(suite_dir: Path, rel_paths: Sequence[str]) -> Path:
    lines = [f"{sha256_file(suite_dir / rel)}  {rel}" for rel in rel_paths]
    content = "\n".join(lines) + ("\n" if lines else "")
    return write_text(suite_dir / "MANIFEST.sha256", content)


def collect_strings(obj: Any) -> set[str]:
    """Recursively collect every string value and dict key in a JSON value."""
    out: set[str] = set()
    if isinstance(obj, str):
        out.add(obj)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(k, str):
                out.add(k)
            out.update(collect_strings(v))
    elif isinstance(obj, list):
        for item in obj:
            out.update(collect_strings(item))
    return out


def entry_strings(entry: Any) -> set[str]:
    return collect_strings(entry)


def extract_id_set(items: Any) -> set[str]:
    """Extract scenario identifier strings (`a/b/c`) from a list of str or dicts."""
    assert isinstance(items, list), f"expected list, got {type(items).__name__}: {items!r}"
    found: set[str] = set()
    for item in items:
        if isinstance(item, str):
            found.add(item)
        elif isinstance(item, dict):
            candidates = [
                v
                for k, v in item.items()
                if isinstance(v, str)
                and v.count("/") >= 2
                and k in ("id", "scenario_id", "key", "name", "scenario")
            ]
            if candidates:
                found.add(candidates[0])
            else:
                slash_vals = [v for v in item.values() if isinstance(v, str) and v.count("/") >= 2]
                if slash_vals:
                    found.add(slash_vals[0])
    return found


def iter_scenario_records(data: dict[str, Any]) -> list[tuple[str, Any]]:
    """Locate scenario records across spec-compliant JSON layouts.

    Supports either a list of scenario dicts (e.g. `data["scenarios"] = [...]`)
    or a mapping keyed by `<capability>/<requirement>/<scenario>`.
    """
    records: list[tuple[str, Any]] = []
    for key, val in data.items():
        if key in ("uncovered", "dangling", "manifest", "manifests", "summary", "stats", "errors"):
            continue
        if isinstance(val, dict):
            for k2, v2 in val.items():
                if isinstance(k2, str) and k2.count("/") >= 2:
                    records.append((k2, v2))
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, dict):
                    sid = _scenario_id_from_dict(item)
                    if sid is not None:
                        records.append((sid, item))
    return records


def _scenario_id_from_dict(item: dict[str, Any]) -> str | None:
    for key in ("id", "scenario_id", "identifier", "key"):
        val = item.get(key)
        if isinstance(val, str) and val.count("/") >= 2:
            return val
    cap = item.get("capability")
    req = item.get("requirement")
    scen = item.get("scenario")
    if all(isinstance(x, str) and x for x in (cap, req, scen)):
        return f"{cap}/{req}/{scen}"
    return None


def find_scenario_record(data: dict[str, Any], scenario_id: str) -> Any:
    """Return the record for `scenario_id`, failing with a rich diagnostic if missing."""
    matches = [rec for sid, rec in iter_scenario_records(data) if sid == scenario_id]
    assert matches, (
        f"scenario {scenario_id!r} not found in JSON report; "
        f"found ids={[sid for sid, _ in iter_scenario_records(data)]}; "
        f"top_keys={sorted(data.keys())}"
    )
    return matches[0]


def has_entry_with_all(entries: Any, required_substrings: Iterable[str]) -> bool:
    """Return True iff at least one element in `entries` contains every required string."""
    req = list(required_substrings)
    if isinstance(entries, list):
        for item in entries:
            strs = entry_strings(item)
            if all(any(r == s or r in s for s in strs) for r in req):
                return True
        return False
    if isinstance(entries, dict):
        for k, v in entries.items():
            strs = entry_strings({k: v})
            if all(any(r == s or r in s for s in strs) for r in req):
                return True
        return False
    return False


def find_manifest_section(data: dict[str, Any]) -> Any:
    """Return the manifest report section (or whole report if flat)."""
    for key in ("manifest", "manifests", "manifest_check", "manifest_issues", "manifest_errors"):
        if key in data:
            return data[key]
    return data


def assert_no_absolute_paths(text: str, *, roots: Sequence[Path], label: str) -> None:
    """Assert that `text` contains no absolute paths from `roots` or host prefixes."""
    forbidden: list[str] = ["/Users/", "/private/tmp/", "/var/folders/"]
    for root in roots:
        for variant in (str(root), str(root.resolve())):
            if variant and variant not in forbidden:
                forbidden.append(variant)
    for token in forbidden:
        assert token not in text, (
            f"absolute path token {token!r} leaked in {label}:\n{text[:1000]}"
        )

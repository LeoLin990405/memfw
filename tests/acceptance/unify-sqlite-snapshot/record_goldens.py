"""Record or check the goldens of the ``unify-sqlite-snapshot`` suite.

    <venv>/bin/python tests/acceptance/unify-sqlite-snapshot/record_goldens.py \
        --tree <checkout of v0.8.2> --record
    <venv>/bin/python tests/acceptance/unify-sqlite-snapshot/record_goldens.py \
        --tree <checkout of any commit> --check

``--tree`` is a checkout of the commit to measure (a throwaway ``git worktree``
is enough).  Like ``tests/acceptance/run_at_ref.sh`` the script points
``PYTHONPATH`` at that checkout's ``src/`` and ``packages/*/src`` and runs the
``memfw`` / ``memfw-mcp`` scripts of the interpreter's venv (``MEMFW_BIN``
overrides), so the product code under measurement is the checkout's, while
this script and ``sqlitesnap_support`` never import ``memfw``.

``--record`` refuses any commit other than ``v0.8.2`` (``4438e615``) unless
``--allow-other-ref`` is given: the card records the goldens on the base.
It writes ``sqlitesnap_golden.py`` next to this script (``--out`` overrides),
as a Python module so that ``run_at_ref.sh`` -- which copies only ``*.py``
files of a suite -- carries it into its throwaway worktree.

``--check`` measures every case again and compares it with the golden module
(exit 1 on any difference).  Run it on the base with the other interpreter to
prove that one golden serves both, and twice on the base to prove the
measurement is stable.

The scratch directory (``--workdir``, default: a new directory under
``$TMPDIR``) is removed at the end unless ``--keep`` is given.
"""

from __future__ import annotations

import argparse
import getpass
import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import sqlitesnap_support as support

SUITE_DIR = Path(__file__).resolve().parent
DEFAULT_OUT = SUITE_DIR / "sqlitesnap_golden.py"
BASE_REF = "v0.8.2"
BASE_SHA = "4438e615a4101b458a3a5213ad396710e2806d48"
GOLDEN_FORMAT = 1


def _tree_head(tree: Path) -> str:
    done = subprocess.run(
        ["git", "-C", str(tree), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        check=False,
    )
    if done.returncode != 0:
        raise SystemExit(f"--tree {tree} is not a git checkout: {done.stderr.strip()}")
    return done.stdout.strip()


def _point_at(tree: Path) -> None:
    """Make every child process import the product from ``tree``."""

    entries = [str(tree), str(tree / "src")]
    for pattern in ("packages/*/src", "packages/adapters/*/src"):
        entries.extend(str(path) for path in sorted(tree.glob(pattern)) if path.is_dir())
    os.environ["PYTHONPATH"] = os.pathsep.join(entries)


def _measure_all(workdir: Path) -> dict[str, dict[str, Any]]:
    template_base = workdir / "template"
    measured: dict[str, dict[str, Any]] = {}
    for number, case_id in enumerate(support.all_case_ids()):
        target = workdir / f"case-{number:02d}"
        result = support.run_case(case_id, target, template_base)
        measured[case_id] = result.golden
        print(f"measured {case_id}", flush=True)
        shutil.rmtree(target, ignore_errors=True)
    return measured


def _render(golden: dict[str, dict[str, Any]], meta: dict[str, Any]) -> str:
    payload = json.dumps(golden, ensure_ascii=False, indent=1, sort_keys=True)
    if '"""' in payload or payload.endswith("\\"):
        raise SystemExit("golden JSON cannot be embedded in a raw triple-quoted string")
    meta_lines = [
        f"    {json.dumps(key)}: {json.dumps(value)}," for key, value in sorted(meta.items())
    ]
    return "\n".join(
        [
            '"""Goldens of the ``unify-sqlite-snapshot`` suite (generated).',
            "",
            "Written by ``record_goldens.py --record`` on the base commit; do not edit",
            "by hand.  ``GOLDEN`` maps a case id of ``sqlitesnap_support`` to its",
            "normalised result.  See README.md for what is masked.",
            '"""',
            "",
            "# ruff: noqa: E501 -- generated JSON, kept verbatim.",
            "",
            "from __future__ import annotations",
            "",
            "import json",
            "from typing import Any",
            "",
            "RECORDED: dict[str, Any] = {",
            *meta_lines,
            "}",
            "",
            'GOLDEN_JSON = r"""',
            payload,
            '"""',
            "",
            "GOLDEN: dict[str, dict[str, Any]] = json.loads(GOLDEN_JSON)",
            "",
        ]
    )


def _load_golden(path: Path) -> dict[str, dict[str, Any]]:
    spec = importlib.util.spec_from_file_location("sqlitesnap_golden_under_check", path)
    if spec is None or spec.loader is None:
        raise SystemExit(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    golden = module.GOLDEN
    if not isinstance(golden, dict):
        raise SystemExit(f"{path.name}: GOLDEN is not a mapping")
    return golden


def _compare(golden: dict[str, dict[str, Any]], measured: dict[str, dict[str, Any]]) -> list[str]:
    problems: list[str] = []
    for case_id in sorted(set(golden) | set(measured)):
        if case_id not in golden:
            problems.append(f"{case_id}: no golden")
            continue
        if case_id not in measured:
            problems.append(f"{case_id}: not measured")
            continue
        expected, actual = golden[case_id], measured[case_id]
        for field in sorted(set(expected) | set(actual)):
            if expected.get(field) != actual.get(field):
                problems.append(
                    f"{case_id} [{field}] differs:\n"
                    + support.diff_lines(
                        json.dumps(expected.get(field), ensure_ascii=False, sort_keys=True),
                        json.dumps(actual.get(field), ensure_ascii=False, sort_keys=True),
                    )
                )
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--record", action="store_true")
    mode.add_argument("--check", action="store_true")
    parser.add_argument("--tree", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--workdir", type=Path)
    parser.add_argument("--keep", action="store_true")
    parser.add_argument("--allow-other-ref", action="store_true")
    args = parser.parse_args(argv)

    tree = args.tree.resolve()
    head = _tree_head(tree)
    if args.record and head != BASE_SHA and not args.allow_other_ref:
        raise SystemExit(f"--record must run on {BASE_REF} ({BASE_SHA}); --tree is at {head}")
    _point_at(tree)
    for key in [key for key in os.environ if key.startswith("MEMFW_") and key != "MEMFW_BIN"]:
        os.environ.pop(key)

    workdir = args.workdir or Path(tempfile.mkdtemp(prefix="sqlitesnap-golden-"))
    workdir.mkdir(parents=True, exist_ok=True)
    try:
        measured = _measure_all(workdir)
    finally:
        if not args.keep:
            shutil.rmtree(workdir, ignore_errors=True)

    leaks = [
        f"{case_id}: {problem}"
        for case_id, value in measured.items()
        for problem in support.golden_leaks(
            json.dumps(value, ensure_ascii=False), (socket.gethostname(), getpass.getuser())
        )
    ]
    if leaks:
        print("unstable or host-specific values in the measurement:", *leaks, sep="\n  ")
        return 1

    if args.record:
        meta = {
            "format": GOLDEN_FORMAT,
            "ref": BASE_REF,
            "commit": head,
            "recorded_with": support.interpreter_tag(),
            "cases": len(measured),
        }
        args.out.write_text(_render(measured, meta), encoding="utf-8")
        print(f"wrote {args.out.name}: {len(measured)} cases from {head[:8]}")
        return 0

    golden = _load_golden(args.out)
    problems = _compare(golden, measured)
    if problems:
        print(f"DIFFERENT: {len(problems)} difference(s) on {head[:8]}")
        for problem in problems:
            print(problem)
        return 1
    print(
        f"identical: {len(measured)} cases on {head[:8]} with {support.interpreter_tag()}",
        flush=True,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""Probe: does *every* degraded run append its record?  (not collected by pytest)

    <venv>/bin/python <suite>/anh_probe_degraded_record.py --runs 300
    <venv>/bin/python <suite>/anh_probe_degraded_record.py --runs 300 --json
    <venv>/bin/python <suite>/anh_probe_degraded_record.py --parallel 12 --runs 2000 --json

规划方裁定 Q31（2026-12-06）把它定为验收工具：``--parallel 12 --runs 2000``（12 个进程并行、合计
24,000 次）时 ``missing_record`` 必须为 0，且每次运行后 ``<state-dir>`` 下没有 ``*.tmp`` 残留
（``tmp_leftovers`` 为 0，点号开头的 ``.xxx.tmp`` 也算——这里用 ``os.walk`` 按名字后缀数，不用会
跳过点号文件的 glob）；否则退出 1。pytest 入口是 ``test_t7_degraded_record_load.py``（只在设了
``ANH_LOAD_PROBE=1`` 时运行，跑满要几十分钟）。

(``<suite>`` is ``tests/acceptance/add-native-hooks``.)

Runs ``memfw hook session-start --root <synthetic vault> --agent test-agent --clearance
local-private`` (a ``bad_args`` degradation, the case of the suite's T5 test) ``--runs``
times, each with a fresh isolated ``HOME`` / ``XDG_STATE_HOME``, and counts the runs
after which ``<state-dir>/degraded.jsonl`` does not exist although the command printed
``memfw-hook: degraded bad_args`` and exited 0 -- a violation of 「每次降级，运行时命令
SHALL 往 ``<state-dir>/degraded.jsonl`` 追加一行 JSON」 (the spec names three reasons
for writing no record: the state dir lies inside the vault, is a symlink, or is not
writable).

Why a probe and not a test: the failure is intermittent.  On the delivery ``a755873e``
it appeared in bursts -- every process in flight at one instant lost its record (27 of
24,300 runs with 12 parallel processes on a machine under load 15-24, in two of five
batches; 0 in serial runs and in every other variant), so a test would be flaky in exactly
the proportion the product is.  Run this with several processes at once
(``--runs 300`` six to twelve times in parallel) and expect ``missing: 0``; the exit
code is 1 otherwise.  Leftover shapes seen: no state directory at all; the directory
with ``degraded.lock`` only; the directory with ``degraded.lock`` and a stray
``.degraded.lock.<hex>.tmp``.

The script only uses public entry points and the pytest-free helpers of the suite.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import anh_cases as C
import anh_support as S

ILLEGAL_CLEARANCE = "local-private"
EXPECTED_STDERR = S.degraded_stderr("bad_args") + "\n"


def tmp_leftovers(state_dir: Path) -> list[str]:
    """Every ``*.tmp`` below ``state_dir``, dot-files included (规划方裁定 Q22 / Q31)."""
    found = []
    if state_dir.exists():
        for directory, _dirs, files in os.walk(state_dir):
            found += [
                (Path(directory) / name).relative_to(state_dir).as_posix()
                for name in files
                if name.endswith(".tmp")
            ]
    return sorted(found)


def run_batch(runs: int, label: str = "") -> dict[str, Any]:
    """``runs`` degraded runs in this process, one after the other; the batch report."""
    private, shared = C.shared_and_private()
    missing: list[dict[str, Any]] = []
    leftovers: list[dict[str, Any]] = []
    odd: list[tuple[int, int, str]] = []
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix=f"anh-probe-record{label}-") as base_text:
        base = Path(base_text)
        template = S.init_template(base / "template-home")
        vault = S.make_vault(
            base,
            "probe-vault",
            template=template,
            memories=[private, shared],
            yaml_extra=S.context_block(),
            home=base / "home",
        )
        for index in range(runs):
            home = base / f"home-{index}"
            home.mkdir()
            xdg = base / f"xdg-{index}"
            xdg.mkdir()
            proc = S.cli(
                "hook",
                "session-start",
                "--root",
                vault,
                "--agent",
                S.MARK_AGENT,
                "--clearance",
                ILLEGAL_CLEARANCE,
                home=home,
                extra_env={"XDG_STATE_HOME": str(xdg)},
                cwd=S.scratch_dir(base, "cwd"),
            )
            if proc.returncode != 0 or proc.stderr != EXPECTED_STDERR:
                odd.append((index, proc.returncode, proc.stderr[:160]))
            hooks = xdg / "memfw" / "hooks"
            entries = (
                sorted(
                    f"{path.relative_to(hooks)} "
                    f"{'dir' if path.is_dir() else path.stat().st_size}"
                    for path in hooks.rglob("*")
                )
                if hooks.exists()
                else []
            )
            stray = tmp_leftovers(hooks)
            if stray:
                leftovers.append({"run": index, "tmp": stray, "entries": entries})
            if not S.degraded_path(hooks).is_file():
                missing.append(
                    {
                        "run": index,
                        "elapsed_s": round(proc.elapsed, 3),
                        "returncode": proc.returncode,
                        "stderr": proc.stderr,
                        "state_dir_exists": hooks.exists(),
                        "entries": entries,
                    }
                )
            shutil.rmtree(home, ignore_errors=True)
            shutil.rmtree(xdg, ignore_errors=True)
    return {
        "runs": runs,
        "seconds": round(time.monotonic() - started, 1),
        "missing_record": len(missing),
        "tmp_leftovers": len(leftovers),
        "other_odd_runs": len(odd),
        "odd_detail": odd[:10],
        "detail": missing[:20],
        "tmp_detail": leftovers[:20],
    }


def run_parallel(parallel: int, runs: int) -> dict[str, Any]:
    """``parallel`` child processes of this script, ``runs`` each, started together."""
    started = time.monotonic()
    me = Path(__file__).resolve()
    children = [
        subprocess.Popen(
            # the script's own directory is the first import path, so the suite's helpers load
            [sys.executable, str(me), "--runs", str(runs), "--json", "--label", f"-{n}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for n in range(parallel)
    ]
    batches = []
    for child in children:
        out, err = child.communicate()
        try:
            batches.append(json.loads(out))
        except ValueError:
            batches.append({"runs": runs, "error": f"exit {child.returncode}: {err[-800:]}"})
    def total(key: str) -> int:
        return sum(int(batch.get(key, 0)) for batch in batches)
    return {
        "parallel": parallel,
        "runs_per_process": runs,
        "runs": parallel * runs,
        "seconds": round(time.monotonic() - started, 1),
        "missing_record": total("missing_record"),
        "tmp_leftovers": total("tmp_leftovers"),
        "other_odd_runs": total("other_odd_runs"),
        "broken_batches": [batch["error"] for batch in batches if "error" in batch],
        "per_process": [
            {key: batch.get(key) for key in ("seconds", "missing_record", "tmp_leftovers")}
            for batch in batches
        ],
        "detail": [item for batch in batches for item in batch.get("detail", [])][:20],
        "tmp_detail": [item for batch in batches for item in batch.get("tmp_detail", [])][:20],
    }


def failed(report: dict[str, Any]) -> bool:
    return bool(
        report["missing_record"]
        or report["tmp_leftovers"]
        or report["other_odd_runs"]
        or report.get("broken_batches")
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="anh_probe_degraded_record")
    parser.add_argument("--runs", type=int, default=100, help="degraded runs per process (100)")
    parser.add_argument("--parallel", type=int, default=1, help="processes at once (default 1)")
    parser.add_argument("--json", action="store_true", help="print one JSON document")
    parser.add_argument("--label", default="", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.parallel > 1:
        report = run_parallel(args.parallel, args.runs)
    else:
        report = run_batch(args.runs, args.label)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=1))
    else:
        print(
            f"runs {report['runs']} in {report['seconds']}s: missing record "
            f"{report['missing_record']}, tmp leftovers {report['tmp_leftovers']}, "
            f"other odd runs {report['other_odd_runs']}"
        )
        for item in report["detail"][:20]:
            print(f"  run {item['run']}: {item['elapsed_s']}s state dir exists="
                  f"{item['state_dir_exists']} entries={item['entries']}")
        for item in report["tmp_detail"][:20]:
            print(f"  run {item['run']}: leftover {item['tmp']}")
    return 1 if failed(report) else 0


if __name__ == "__main__":
    raise SystemExit(main())

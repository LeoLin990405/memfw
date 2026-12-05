"""Risk matrix report: run the R1-R4 acceptance suite and sum it per channel.

Two halves live here.

* Parent (:func:`main`): parses ``--disable CH --reason TEXT`` pairs, starts a
  child ``python -m pytest`` on the suite with this module loaded as a plugin,
  reads the raw per-test record the child wrote, and turns it into the report
  (:func:`build_report`). It prints the report as JSON and, with ``--json``,
  writes it to a file.
* Child (:func:`pytest_configure` and the recorder it registers): only active
  when ``MEMFW_RISK_MATRIX_OUT`` is set. It checks each collected test's
  ``risk_channel`` marker and ``xfail`` marker against the three-party
  contract, drops the tests of disabled channels from the run, and records
  every phase outcome by node id.

The report carries node ids, channel names, gap ids (``G<n>``), counts and the
operator's own disable reasons. It never carries assertion text, captured
output or test data.

Exit codes: 0 clean; 1 new failures or contract problems; 2 usage error;
3 the child pytest could not produce a result.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any, NoReturn

from eval.risk_matrix import CHANNELS

SCHEMA = "risk-matrix-report-v1"
RAW_SCHEMA = "risk-matrix-raw-v1"
MARKER = "risk_channel"
GAP_PREFIX = "known gap G"
_GAP = re.compile(r"known gap (G[0-9]+)\b")
ENV_OUT = "MEMFW_RISK_MATRIX_OUT"
ENV_DISABLED = "MEMFW_RISK_MATRIX_DISABLED"
REPO = Path(__file__).resolve().parents[2]
DEFAULT_SUITE = Path("tests") / "acceptance" / "risk_matrix"
DEFAULT_TIMEOUT = 1800.0
MAX_REASON = 500

EXIT_OK = 0
EXIT_RED = 1
EXIT_USAGE = 2
EXIT_RUNNER = 3

# pytest exit codes that still mean "a run happened and results are complete".
_PYTEST_DONE = {0, 1, 5}
_DROP_ENV = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "PYTEST_ADDOPTS",
    "PYTEST_PLUGINS",
    "PYTEST_XDIST_AUTO_NUM_WORKERS",
)
_XPASS_STRICT = "[XPASS(strict)]"


# =========================================================================== child side


def _channel_of(marks: Sequence[Any]) -> tuple[str | None, str | None]:
    """Channel from the ``risk_channel`` marks of one test, or a problem code.

    Exactly one channel is allowed. The same mark repeated with the same value
    (say on the module and the function) is not ambiguous and is accepted.
    """

    values: set[str] = set()
    for mark in marks:
        if len(mark.args) != 1 or mark.kwargs or not isinstance(mark.args[0], str):
            return None, "channel_marker_shape"
        values.add(mark.args[0])
    if not values:
        return None, "no_channel"
    if len(values) > 1:
        return None, "multiple_channels"
    (value,) = values
    if value not in CHANNELS:
        return None, "unknown_channel"
    return value, None


def _gap_of(marks: Sequence[Any], strict_default: bool) -> tuple[str | None, str | None]:
    """Gap id from the ``xfail`` marks of one test, or a problem code.

    A known gap is one unconditional ``xfail(strict=True, reason="known gap
    G<n>; ...")``. Anything else that would turn a failure into an xfail
    (non-strict, conditional, ``run=False``, other reason, two marks) is a
    contract problem, because it could hide a real failure.
    """

    if not marks:
        return None, None
    if len(marks) > 1:
        return None, "xfail_multiple"
    mark = marks[0]
    if mark.args or "condition" in mark.kwargs:
        return None, "xfail_conditional"
    if mark.kwargs.get("run", True) is not True:
        return None, "xfail_run_false"
    if mark.kwargs.get("strict", strict_default) is not True:
        return None, "xfail_not_strict"
    reason = mark.kwargs.get("reason", "")
    found = _GAP.match(reason) if isinstance(reason, str) else None
    if not isinstance(reason, str) or not reason.startswith(GAP_PREFIX) or found is None:
        return None, "xfail_reason"
    return found.group(1), None


def _exception_kind(excinfo: Any) -> str:
    """``assertion`` for AssertionError or ``pytest.fail``, else ``error``."""

    import pytest

    if excinfo.errisinstance((AssertionError, pytest.fail.Exception)):
        return "assertion"
    return "error"


def _make_recorder(out: Path, disabled: frozenset[str]) -> Any:
    import pytest

    class _Recorder:
        def __init__(self) -> None:
            self.items: dict[str, dict[str, Any]] = {}
            self.collection_errors: list[str] = []
            self.deselected: dict[str, int] = {name: 0 for name in CHANNELS}

        def pytest_collectreport(self, report: Any) -> None:
            if report.failed:
                self.collection_errors.append(str(report.nodeid))

        @pytest.hookimpl(trylast=True)
        def pytest_collection_modifyitems(self, config: Any, items: list[Any]) -> None:
            strict_default = bool(config.getini("xfail_strict"))
            keep: list[Any] = []
            dropped: list[Any] = []
            for item in items:
                channel, channel_problem = _channel_of(list(item.iter_markers(MARKER)))
                if channel is not None and channel in disabled:
                    self.deselected[channel] += 1
                    dropped.append(item)
                    continue
                gap, gap_problem = _gap_of(list(item.iter_markers("xfail")), strict_default)
                self.items[item.nodeid] = {
                    "channel": channel,
                    "gap": gap,
                    "problems": [code for code in (channel_problem, gap_problem) if code],
                    "phases": {},
                }
                keep.append(item)
            if dropped:
                config.hook.pytest_deselected(items=dropped)
                items[:] = keep

        @pytest.hookimpl(wrapper=True)
        def pytest_runtest_makereport(self, item: Any, call: Any) -> Any:
            report = yield
            record = self.items.get(item.nodeid)
            if record is not None:
                record["phases"].setdefault(call.when, {})["exception"] = (
                    None if call.excinfo is None else _exception_kind(call.excinfo)
                )
            return report

        def pytest_runtest_logreport(self, report: Any) -> None:
            record = self.items.get(report.nodeid)
            if record is None:
                return
            longrepr = report.longrepr
            record["phases"].setdefault(report.when, {}).update(
                {
                    "outcome": str(report.outcome),
                    "wasxfail": hasattr(report, "wasxfail"),
                    "xpass_strict": isinstance(longrepr, str)
                    and longrepr.startswith(_XPASS_STRICT),
                }
            )

        def pytest_sessionfinish(self, session: Any, exitstatus: Any) -> None:
            raw = {
                "schema": RAW_SCHEMA,
                "items": self.items,
                "collection_errors": sorted(self.collection_errors),
                "deselected": self.deselected,
                "exitstatus": int(exitstatus),
            }
            tmp = out.with_name(out.name + ".part")
            tmp.write_text(json.dumps(raw, sort_keys=True), encoding="utf-8")
            os.replace(tmp, out)

    return _Recorder()


def pytest_configure(config: Any) -> None:
    """Child-side entry: register the recorder only when the parent asked for it."""

    out = os.environ.get(ENV_OUT)
    if not out:
        return
    config.addinivalue_line(
        "markers", f"{MARKER}(name): risk matrix channel, one of {', '.join(CHANNELS)}"
    )
    wanted = os.environ.get(ENV_DISABLED, "")
    disabled = frozenset(name for name in wanted.split(",") if name in CHANNELS)
    config.pluginmanager.register(_make_recorder(Path(out), disabled), "risk-matrix-recorder")


# =========================================================================== classification


def classify(record: Mapping[str, Any]) -> str:
    """Final outcome of one recorded test.

    ``passed``, ``skipped`` and ``known_gap`` are fine; every other value is a
    new failure kind: ``failed`` (call phase), ``error`` (setup or teardown),
    ``xpass_strict`` (a known gap now passes), ``xpass`` (non-strict pass of an
    xfail), ``xfail_not_assertion`` (a known gap failed with something other
    than an assertion, for example an ImportError), ``undeclared_xfail``
    (``pytest.xfail()`` without a known-gap marker) and ``not_run``.
    """

    phases: Mapping[str, Mapping[str, Any]] = record.get("phases") or {}
    ordered = [(when, phases[when]) for when in ("setup", "call", "teardown") if when in phases]
    for when, phase in ordered:
        if phase.get("outcome") == "failed":
            if phase.get("xpass_strict"):
                return "xpass_strict"
            return "failed" if when == "call" else "error"
    for _when, phase in ordered:
        if phase.get("wasxfail"):
            if phase.get("outcome") == "passed":
                return "xpass"
            if record.get("gap") is None:
                return "undeclared_xfail"
            if phase.get("exception") != "assertion":
                return "xfail_not_assertion"
            return "known_gap"
    if any(phase.get("outcome") == "skipped" for _when, phase in ordered):
        return "skipped"
    call = phases.get("call")
    if call is not None and call.get("outcome") == "passed":
        return "passed"
    return "not_run"


def _empty_channel() -> dict[str, Any]:
    return {
        "status": "ran",
        "cases": 0,
        "passed": 0,
        "failed": 0,
        "known_gaps": 0,
        "declared_known_gaps": 0,
        "skipped": 0,
        "new_failures": [],
        "known_gap_list": [],
        "skipped_list": [],
    }


def build_report(
    raw: Mapping[str, Any],
    disabled: Mapping[str, str],
    *,
    suite: str,
    elapsed: float | None = None,
) -> dict[str, Any]:
    """Turn the child's raw record into the report. Pure; no I/O."""

    channels: dict[str, dict[str, Any]] = {name: _empty_channel() for name in CHANNELS}
    unassigned: dict[str, Any] = {"cases": 0, "new_failures": []}
    new_failures: list[dict[str, Any]] = []
    contract: list[dict[str, str]] = []
    hints: list[str] = []
    items: Mapping[str, Mapping[str, Any]] = raw.get("items") or {}
    for nodeid in sorted(items):
        record = items[nodeid]
        channel = record.get("channel")
        problems = list(record.get("problems") or [])
        for code in problems:
            contract.append({"id": nodeid, "problem": code})
        outcome = classify(record)
        bucket: dict[str, Any] = channels[channel] if channel in channels else unassigned
        bucket["cases"] += 1
        if channel in channels and record.get("gap") is not None:
            bucket["declared_known_gaps"] += 1
        # A test that breaks the marker contract is a new failure whatever its
        # outcome: its pass, skip or xfail cannot be trusted.
        kind = "contract:" + problems[0] if problems else outcome
        if kind == "passed":
            bucket["passed"] += 1
        elif kind == "skipped":
            bucket["skipped"] += 1
            bucket["skipped_list"].append(nodeid)
        elif kind == "known_gap":
            bucket["known_gaps"] += 1
            bucket["known_gap_list"].append({"id": nodeid, "gap": record.get("gap")})
        else:
            bucket["new_failures"].append(nodeid)
            if channel in channels:
                bucket["failed"] += 1
            new_failures.append({"id": nodeid, "channel": channel, "kind": kind})
            if kind == "xpass_strict":
                hints.append(
                    f"{nodeid}: known gap {record.get('gap')} now passes; remove its xfail marker"
                )
    for nodeid in raw.get("collection_errors") or []:
        new_failures.append({"id": str(nodeid), "channel": None, "kind": "collection_error"})
        unassigned["new_failures"].append(str(nodeid))
    deselected: Mapping[str, int] = raw.get("deselected") or {}
    for name in CHANNELS:
        if name in disabled:
            channels[name]["status"] = "disabled"
            channels[name]["reason"] = disabled[name]
            channels[name]["deselected"] = int(deselected.get(name, 0))
        elif channels[name]["cases"] == 0:
            channels[name]["status"] = "empty"
            contract.append({"id": name, "problem": "empty_channel"})
    new_failures.sort(key=lambda row: (row["id"], row["kind"]))
    totals = {
        field: sum(int(channels[name][field]) for name in CHANNELS)
        for field in ("cases", "passed", "failed", "known_gaps", "skipped")
    }
    totals["unassigned"] = int(unassigned["cases"])
    report: dict[str, Any] = {
        "schema": SCHEMA,
        "suite": suite,
        "ok": not new_failures and not contract,
        "channels": channels,
        "unassigned": unassigned,
        "disabled": [
            {"channel": name, "reason": disabled[name]} for name in CHANNELS if name in disabled
        ],
        "new_failures": new_failures,
        "contract_errors": contract,
        "hints": hints,
        "totals": totals,
        "pytest_exit": raw.get("exitstatus"),
    }
    if elapsed is not None:
        report["elapsed_seconds"] = round(elapsed, 1)
    return report


# =========================================================================== parent side


class UsageError(Exception):
    """Bad command line; exit 2."""


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> NoReturn:
        raise UsageError(message)


class _Disable(argparse.Action):
    def __call__(self, parser: Any, namespace: Any, values: Any, option: Any = None) -> None:
        pairs = getattr(namespace, "pairs", None) or []
        pairs.append([str(values), None])
        namespace.pairs = pairs


class _Reason(argparse.Action):
    def __call__(self, parser: Any, namespace: Any, values: Any, option: Any = None) -> None:
        pairs = getattr(namespace, "pairs", None) or []
        if not pairs or pairs[-1][1] is not None:
            raise UsageError("--reason must follow its own --disable")
        pairs[-1][1] = str(values)
        namespace.pairs = pairs


def _parser() -> _Parser:
    parser = _Parser(
        prog="python -m eval.risk_matrix",
        description="Run the risk matrix acceptance suite and report per channel.",
    )
    parser.add_argument(
        "--disable",
        action=_Disable,
        metavar="CHANNEL",
        help=f"skip one channel ({', '.join(CHANNELS)}); must be followed by --reason",
    )
    parser.add_argument("--reason", action=_Reason, help="why the channel before it is disabled")
    parser.add_argument("--json", type=Path, metavar="OUT", help="also write the report here")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help=argparse.SUPPRESS)
    parser.add_argument("--suite", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--quiet", action="store_true", help="do not echo pytest output")
    parser.set_defaults(pairs=None)
    return parser


def parse_disabled(pairs: Sequence[Sequence[Any]] | None) -> dict[str, str]:
    """``{channel: reason}`` from ``--disable``/``--reason`` pairs, or UsageError."""

    disabled: dict[str, str] = {}
    for channel, reason in pairs or []:
        if channel not in CHANNELS:
            raise UsageError(f"unknown channel {channel!r}; use one of {', '.join(CHANNELS)}")
        if channel in disabled:
            raise UsageError(f"channel {channel} disabled twice")
        if reason is None or not str(reason).strip():
            raise UsageError(f"--disable {channel} needs a non-empty --reason")
        text = str(reason).strip()
        if len(text) > MAX_REASON:
            raise UsageError(f"--reason for {channel} is longer than {MAX_REASON} characters")
        disabled[channel] = text
    if len(disabled) == len(CHANNELS):
        raise UsageError("every channel is disabled; nothing would run")
    return disabled


def _suite_label(suite: Path) -> str:
    try:
        return suite.resolve().relative_to(REPO).as_posix()
    except ValueError:
        return suite.as_posix()


def _child_env(out: Path, disabled: Mapping[str, str]) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _DROP_ENV}
    env[ENV_OUT] = str(out)
    env[ENV_DISABLED] = ",".join(name for name in CHANNELS if name in disabled)
    return env


def run_suite(
    suite: Path, disabled: Mapping[str, str], *, timeout: float, quiet: bool
) -> dict[str, Any]:
    """Run the suite in a child pytest and return its raw record.

    Raises RuntimeError with a short code when no complete record comes back.
    """

    with tempfile.TemporaryDirectory(prefix="risk-matrix-") as scratch:
        out = Path(scratch) / "raw.json"
        command = [
            sys.executable,
            "-m",
            "pytest",
            str(suite),
            "-p",
            "eval.risk_matrix.report",
            "-p",
            "no:cacheprovider",
            "-p",
            "no:xdist",
            "-p",
            "no:randomly",
            "-o",
            "addopts=",
            "--continue-on-collection-errors",
            "-q",
        ]
        try:
            done = subprocess.run(
                command,
                cwd=REPO,
                env=_child_env(out, disabled),
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise RuntimeError("pytest_timeout") from None
        if not quiet:
            sys.stderr.write(done.stdout)
            sys.stderr.write(done.stderr)
        if done.returncode not in _PYTEST_DONE:
            raise RuntimeError(f"pytest_exit_{done.returncode}")
        try:
            raw = json.loads(out.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise RuntimeError("no_record") from None
    if not isinstance(raw, dict) or raw.get("schema") != RAW_SCHEMA:
        raise RuntimeError("no_record")
    return raw


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    try:
        args = parser.parse_args(argv)
        disabled = parse_disabled(args.pairs)
        if args.timeout <= 0:
            raise UsageError("--timeout must be positive")
    except UsageError as exc:
        parser.print_usage(sys.stderr)
        print(f"usage error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    suite = args.suite if args.suite is not None else REPO / DEFAULT_SUITE
    if not suite.is_dir():
        print("risk matrix: suite_missing", file=sys.stderr)
        return EXIT_RUNNER
    started = time.monotonic()
    try:
        raw = run_suite(suite, disabled, timeout=args.timeout, quiet=args.quiet)
    except RuntimeError as exc:
        print(f"risk matrix: {exc}", file=sys.stderr)
        return EXIT_RUNNER
    report = build_report(
        raw, disabled, suite=_suite_label(suite), elapsed=time.monotonic() - started
    )
    text = json.dumps(report, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if args.json is not None:
        _write(args.json, text)
    sys.stdout.write(text)
    for hint in report["hints"]:
        print(f"hint: {hint}", file=sys.stderr)
    return EXIT_OK if report["ok"] else EXIT_RED


__all__ = [
    "CHANNELS",
    "GAP_PREFIX",
    "SCHEMA",
    "UsageError",
    "build_report",
    "classify",
    "main",
    "parse_disabled",
    "pytest_configure",
    "run_suite",
]

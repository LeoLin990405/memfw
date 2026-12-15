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
output or test data; the parameter part of a node id is replaced by a
content-free ``[p<n>]`` inside the child, before anything is written.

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
DEFAULT_TIMEOUT = 7200.0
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
# The tester's gap assertion type (tests/acceptance/risk_matrix/risk_support.py).
# Matched by class name along the MRO, so the reporter never imports the suite.
GAP_EXCEPTION = "GapAssertionError"


# =========================================================================== child side


def _channel_of(marks: Sequence[Any]) -> tuple[str | None, str | None]:
    """Channel from the ``risk_channel`` marks of one test, and a problem code.

    Exactly one ``risk_channel`` mark is allowed. Two marks with different
    values are ``multiple_channels`` (no channel). The same valid value twice
    (say on the module and on the function) is ``channel_marker_repeated``:
    the contract says one mark per test, and a repeated mark is how a later
    edit silently turns into two channels. The channel is still unambiguous,
    so it is returned with the problem: the test stays in its channel (a
    contract failure there, or a note when that channel is disabled).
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
    if len(marks) > 1:
        return value, "channel_marker_repeated"
    return value, None


def _strict_default(config: Any) -> bool:
    """The ``strict`` value pytest uses for an xfail mark without one.

    pytest 9 reads ``strict_xfail``, then ``strict``; older versions read
    ``xfail_strict``. An unknown ini name raises ValueError and is skipped.
    """

    for name in ("strict_xfail", "strict", "xfail_strict"):
        try:
            value = config.getini(name)
        except ValueError:
            continue
        if value is not None:
            return bool(value)
    return False


def _is_gap_exception(cls: Any) -> bool:
    """True for ``GapAssertionError`` (or a subclass): an AssertionError by that name."""

    if not isinstance(cls, type) or not issubclass(cls, AssertionError):
        return False
    return any(base.__name__ == GAP_EXCEPTION for base in cls.__mro__)


def _gap_of(marks: Sequence[Any], strict_default: bool) -> tuple[str | None, str | None]:
    """Gap id from the ``xfail`` marks of one test, or a problem code.

    A known gap is exactly one unconditional ``xfail(strict=True,
    raises=GapAssertionError, reason="known gap G<n>; ...")``. Anything else
    that would turn a failure into an xfail (non-strict, conditional,
    ``run=False``, other reason, two marks, no ``raises=`` or another
    exception type in it) is a contract problem, because it could hide a real
    failure: without ``raises=GapAssertionError`` an ordinary precondition
    ``assert`` would xfail as if it were the gap.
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
    strict = mark.kwargs.get("strict")
    if strict is None:
        strict = strict_default
    if strict is not True:
        return None, "xfail_not_strict"
    reason = mark.kwargs.get("reason", "")
    found = _GAP.match(reason) if isinstance(reason, str) else None
    if not isinstance(reason, str) or not reason.startswith(GAP_PREFIX) or found is None:
        return None, "xfail_reason"
    if "raises" not in mark.kwargs or mark.kwargs["raises"] is None:
        return None, "xfail_missing_raises"
    if not _is_gap_exception(mark.kwargs["raises"]):
        return None, "xfail_wrong_raises"
    return found.group(1), None


def _exception_kind(excinfo: Any) -> str:
    """``gap_assertion``, ``assertion`` (other AssertionError or ``pytest.fail``),
    ``imperative_xfail`` or ``error``.

    ``pytest.xfail()`` raises a subclass of the ``pytest.fail`` exception; it
    is ``imperative_xfail``, never an assertion.
    """

    import pytest

    if excinfo.errisinstance(pytest.xfail.Exception):
        return "imperative_xfail"
    if _is_gap_exception(excinfo.type):
        return "gap_assertion"
    if excinfo.errisinstance((AssertionError, pytest.fail.Exception)):
        return "assertion"
    return "error"


def _make_recorder(out: Path, disabled: frozenset[str]) -> Any:
    import pytest

    class _Recorder:
        def __init__(self) -> None:
            # Keyed by the public id (see :func:`public_ids`); raw node ids,
            # which may carry parameter values, never leave this process.
            self.items: dict[str, dict[str, Any]] = {}
            self.public: dict[str, str] = {}
            self.collection_errors: list[str] = []
            self.skipped_modules: list[str] = []
            self.deselected: dict[str, int] = {name: 0 for name in CHANNELS}
            self.disabled_problems: dict[str, list[dict[str, str]]] = {}
            self.in_body: str | None = None

        def pytest_collectreport(self, report: Any) -> None:
            # A module-level skip (pytest.skip(allow_module_level=True),
            # importorskip) removes its tests before they are items; record it.
            if report.failed:
                self.collection_errors.append(scrub_id(str(report.nodeid)))
            elif report.skipped:
                self.skipped_modules.append(scrub_id(str(report.nodeid)))

        @pytest.hookimpl(trylast=True)
        def pytest_collection_modifyitems(self, config: Any, items: list[Any]) -> None:
            strict_default = _strict_default(config)
            keep: list[Any] = []
            dropped: list[Any] = []
            # Numbered over the whole collection, before disabled channels are
            # dropped, so an id does not change when another channel is off.
            self.public = public_ids([str(item.nodeid) for item in items])
            for item in items:
                public = self.public[str(item.nodeid)]
                channel, channel_problem = _channel_of(list(item.iter_markers(MARKER)))
                gap, gap_problem = _gap_of(list(item.iter_markers("xfail")), strict_default)
                problems = [code for code in (channel_problem, gap_problem) if code]
                if channel is not None and channel in disabled:
                    # Checked, then dropped: the report lists the problems of a
                    # disabled channel as notes so they are not forgotten.
                    self.deselected[channel] += 1
                    notes = self.disabled_problems.setdefault(channel, [])
                    notes.extend({"id": public, "problem": code} for code in problems)
                    dropped.append(item)
                    continue
                self.items[public] = {
                    "channel": channel,
                    "gap": gap,
                    "problems": problems,
                    "phases": {},
                }
                keep.append(item)
            if dropped:
                config.hook.pytest_deselected(items=dropped)
                items[:] = keep

        @pytest.hookimpl(wrapper=True)
        def pytest_runtest_makereport(self, item: Any, call: Any) -> Any:
            report = yield
            record = self._record(item.nodeid)
            # A subtest builds its report while the test body is still running;
            # the test's own phase reports come after the body returns.
            if record is not None and self.in_body != item.nodeid:
                phase = record["phases"].setdefault(call.when, {})
                # First report of a phase wins; a second one (a rerun plugin or
                # a custom runtest protocol) is flagged, not merged.
                if "exception" in phase:
                    phase["repeated"] = True
                else:
                    phase["exception"] = (
                        None if call.excinfo is None else _exception_kind(call.excinfo)
                    )
            return report

        @pytest.hookimpl(wrapper=True)
        def pytest_runtest_call(self, item: Any) -> Any:
            self.in_body = item.nodeid
            try:
                return (yield)
            finally:
                self.in_body = None

        def _record(self, nodeid: str) -> dict[str, Any] | None:
            public = self.public.get(str(nodeid))
            return None if public is None else self.items.get(public)

        def pytest_runtest_logreport(self, report: Any) -> None:
            record = self._record(report.nodeid)
            if record is None:
                return
            if type(report).__name__ == "SubtestReport":
                # pytest's subtests fixture or unittest subTest: one report per
                # subtest under the test's own node id. Counted, not merged.
                sub = record.setdefault("subtests", {"total": 0, "failed": 0})
                sub["total"] += 1
                sub["failed"] += int(bool(report.failed))
                return
            longrepr = report.longrepr
            phase = record["phases"].setdefault(report.when, {})
            if "outcome" in phase:
                phase["repeated"] = True
                return
            phase.update(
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
                "skipped_modules": sorted(self.skipped_modules),
                "deselected": self.deselected,
                "disabled_problems": self.disabled_problems,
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
    new failure kind:

    * ``repeated_report``: a phase reported twice (rerun plugin, custom protocol);
    * ``error``: setup or teardown failed;
    * ``xfail_outside_call``: an xfail swallowed a setup or teardown exception
      (a broken fixture must not pass as a known gap);
    * ``failed``: the call phase failed;
    * ``subtest_failed``: a subtest failed (the test's own call may still pass);
    * ``xpass_strict``: a known gap now passes (remove its xfail);
    * ``xpass``: an xfail passed without strict;
    * ``undeclared_xfail``: the test xfailed with no known-gap marker;
    * ``xfail_not_assertion``: a known gap failed with something other than an
      assertion, for example an ImportError or ``pytest.xfail()``;
    * ``xfail_not_gap_assertion``: a known gap failed with a plain assertion
      (a precondition or positive control), not ``GapAssertionError``;
    * ``known_gap_skipped``: a known-gap test was skipped, so the gap was not
      shown to still exist;
    * ``not_run``: no call phase came back.
    """

    phases: Mapping[str, Mapping[str, Any]] = record.get("phases") or {}
    if any(phase.get("repeated") for phase in phases.values()):
        return "repeated_report"
    for when in ("setup", "teardown"):
        phase = phases.get(when) or {}
        if phase.get("outcome") == "failed":
            return "error"
        if phase.get("wasxfail"):
            return "xfail_outside_call"
    call = phases.get("call")
    if call is not None:
        if call.get("outcome") == "failed":
            return "xpass_strict" if call.get("xpass_strict") else "failed"
        if (record.get("subtests") or {}).get("failed"):
            return "subtest_failed"
        if call.get("wasxfail"):
            if call.get("outcome") == "passed":
                return "xpass"
            if record.get("gap") is None:
                return "undeclared_xfail"
            exception = call.get("exception")
            if exception == "gap_assertion":
                return "known_gap"
            if exception == "assertion":
                return "xfail_not_gap_assertion"
            return "xfail_not_assertion"
    if any(phase.get("outcome") == "skipped" for phase in phases.values()):
        return "known_gap_skipped" if record.get("gap") is not None else "skipped"
    if call is not None and call.get("outcome") == "passed":
        return "passed"
    return "not_run"


_PUBLIC_PARAM = re.compile(r"\[p([0-9]+)\]\Z")


def _split_param(nodeid: str) -> tuple[str, bool]:
    """``(head, has_param)``: the parameter part starts at the first ``[``
    after the file path (the path itself may hold brackets; class and function
    names cannot; the parameter id may hold anything, ``::`` and ``]``
    included)."""

    prefix, sep, last = nodeid.partition("::")
    if not sep:
        return nodeid, False
    name, bracket, _rest = last.partition("[")
    if not bracket:
        return nodeid, False
    return f"{prefix}::{name}", True


def public_id(nodeid: str, index: int) -> str:
    """Node id for the report: the parameter part becomes ``[p<index>]``.

    pytest builds ``test_x[<id>]`` from the parameter values when no ``ids``
    are given, so any parameter id may copy synthetic text into the report.
    The report never keeps it, whatever its characters: the parameter part is
    replaced by a content-free number. Ids without a parameter are unchanged.
    """

    head, has_param = _split_param(nodeid)
    return f"{head}[p{index}]" if has_param else nodeid


def public_ids(nodeids: Sequence[str]) -> dict[str, str]:
    """``{raw node id: public id}``; parameters numbered per test in collection order.

    The n-th parametrized case of one test function (counted in the order
    pytest collected them) is ``<test>[p<n>]``, starting at 0. The same suite
    collected the same way gives the same ids.
    """

    seen: dict[str, int] = {}
    out: dict[str, str] = {}
    for nodeid in nodeids:
        if nodeid in out:
            continue
        head, has_param = _split_param(nodeid)
        if not has_param:
            out[nodeid] = nodeid
            continue
        index = seen.get(head, 0)
        seen[head] = index + 1
        out[nodeid] = public_id(nodeid, index)
    return out


def scrub_id(nodeid: str) -> str:
    """A node id with no known collection position (collector reports): any
    parameter part becomes ``[p]``."""

    head, has_param = _split_param(nodeid)
    return f"{head}[p]" if has_param else nodeid


def _order(nodeid: str) -> tuple[str, int]:
    """Sort key: ``test[p2]`` before ``test[p10]``."""

    found = _PUBLIC_PARAM.search(nodeid)
    if found is None:
        return nodeid, -1
    return nodeid[: found.start()], int(found.group(1))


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
    # The child already replaced parameter parts (public_ids); keys are public.
    items: Mapping[str, Mapping[str, Any]] = raw.get("items") or {}
    for nodeid in sorted(items, key=_order):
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
    for key, kind in (
        ("collection_errors", "collection_error"),
        ("skipped_modules", "module_skipped"),
    ):
        for raw_id in raw.get(key) or []:
            nodeid = scrub_id(str(raw_id))
            new_failures.append({"id": nodeid, "channel": None, "kind": kind})
            unassigned["new_failures"].append(nodeid)
    deselected: Mapping[str, int] = raw.get("deselected") or {}
    notes: Mapping[str, Sequence[Mapping[str, str]]] = raw.get("disabled_problems") or {}
    for name in CHANNELS:
        row = channels[name]
        if name in disabled:
            row["status"] = "disabled"
            row["reason"] = disabled[name]
            row["deselected"] = int(deselected.get(name, 0))
            row["contract_notes"] = sorted(
                ({"id": str(n["id"]), "problem": str(n["problem"])} for n in notes.get(name, [])),
                key=lambda n: (_order(n["id"]), n["problem"]),
            )
        elif row["cases"] == 0:
            row["status"] = "empty"
            contract.append({"id": name, "problem": "empty_channel"})
        elif row["skipped"] == row["cases"]:
            row["status"] = "all_skipped"
            contract.append({"id": name, "problem": "all_skipped"})
    if raw.get("exitstatus") == 1 and not new_failures and not contract:
        # pytest saw a failure that no recorded test explains; do not report green.
        contract.append({"id": "pytest", "problem": "pytest_exit_mismatch"})
    new_failures.sort(key=lambda row: (_order(row["id"]), row["kind"]))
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
        allow_abbrev=False,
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
        # Outside the repository (unit-test stand-ins): no physical path.
        return "<external>"


def _child_env(out: Path, disabled: Mapping[str, str]) -> dict[str, str]:
    env = {key: value for key, value in os.environ.items() if key not in _DROP_ENV}
    env[ENV_OUT] = str(out)
    # Only the plugins named with -p: an auto-loaded rerun or timeout plugin
    # could rewrite outcomes.
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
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


def _check_adjacent(argv: Sequence[str]) -> None:
    """Each ``--reason`` must come right after its ``--disable <channel>``."""

    for index, token in enumerate(argv):
        if token != "--reason" and not token.startswith("--reason="):
            continue
        before = argv[index - 1] if index >= 1 else ""
        two_before = argv[index - 2] if index >= 2 else ""
        if not (two_before == "--disable" or before.startswith("--disable=")):
            raise UsageError("--reason must come right after its --disable <channel>")


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    tokens = list(sys.argv[1:] if argv is None else argv)
    try:
        _check_adjacent(tokens)
        args = parser.parse_args(tokens)
        disabled = parse_disabled(args.pairs)
        if args.timeout <= 0:
            raise UsageError("--timeout must be positive")
    except UsageError as exc:
        parser.print_usage(sys.stderr)
        print(f"usage error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    # Resolved here: the child runs with cwd at the repository root.
    suite = (args.suite if args.suite is not None else REPO / DEFAULT_SUITE).resolve()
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
    sys.stdout.write(text)
    for hint in report["hints"]:
        print(f"hint: {hint}", file=sys.stderr)
    if args.json is not None:
        try:
            _write(args.json, text)
        except (OSError, ValueError):
            print("risk matrix: json_write_failed", file=sys.stderr)
            return EXIT_RUNNER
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
    "public_id",
    "public_ids",
    "pytest_configure",
    "run_suite",
]

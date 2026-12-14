"""Unit tests for ``python -m eval.risk_matrix`` (add-risk-test-matrix D2/D3).

Requirement: 矩阵报告; Requirement: 通道开关

The tester's real suite is written in parallel, so these tests build small
stand-in suites under ``tmp_path`` that follow the three-party contract
(``risk_channel`` marker, ``xfail(strict=True, raises=GapAssertionError,
reason="known gap G<n>; ...")``) and run the reporter on them through
``--suite``. Each stand-in suite gets its own ``gap_support.GapAssertionError``
(an ``AssertionError`` subclass by that name, like the tester's
``risk_support.GapAssertionError``). Everything is synthetic.
"""

from __future__ import annotations

import contextlib
import io
import json
import textwrap
from pathlib import Path
from typing import Any

import pytest

from eval.risk_matrix import CHANNELS
from eval.risk_matrix import report as rm

_MARK = "ZZ-SYNTH-MARK-4471"  # must never reach the report

_CONFTEST = """
def pytest_configure(config):
    config.addinivalue_line("markers", "risk_channel(name): risk matrix channel")
"""

_GAP = (
    "pytest.mark.xfail(strict=True, raises=GapAssertionError, "
    'reason="known gap G{n}; closed by fix-x")'
)

_GAP_SUPPORT = """
class GapAssertionError(AssertionError):
    pass
"""


def _suite(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "conftest.py").write_text(_CONFTEST, encoding="utf-8")
    (root / "gap_support.py").write_text(_GAP_SUPPORT, encoding="utf-8")
    for name, body in files.items():
        (root / name).write_text(textwrap.dedent(body), encoding="utf-8")
    return root


def _green_files(gap_passes: bool = False, r2_fails: bool = False) -> dict[str, str]:
    gap_body = "assert True" if gap_passes else f'raise GapAssertionError("{_MARK} leaked")'
    r2_body = f'assert False, "{_MARK}"' if r2_fails else "assert True"
    return {
        "test_r1.py": f"""
            import pytest

            pytestmark = pytest.mark.risk_channel("R1")

            def test_private_hidden():
                assert "{_MARK}"

            @pytest.mark.parametrize("value", ["null", "blank"])
            def test_odd_privacy(value):
                assert value
        """,
        "test_r2.py": f"""
            import pytest

            @pytest.mark.risk_channel("R2")
            def test_remember_only_candidate():
                {r2_body}
        """,
        "test_r3.py": f"""
            import pytest
            from gap_support import GapAssertionError

            @pytest.mark.risk_channel("R3")
            def test_residue_zero():
                assert True

            @pytest.mark.risk_channel("R3")
            @{_GAP.format(n=3)}
            def test_rewrite_blocked():
                {gap_body}
        """,
        "test_r3b.py": f"""
            import pytest
            from gap_support import GapAssertionError

            @pytest.mark.risk_channel("R3b")
            @{_GAP.format(n=2)}
            def test_lesson_private():
                raise GapAssertionError("{_MARK}")

            @pytest.mark.risk_channel("R3b")
            def test_open_question_private():
                assert True
        """,
        "test_r4.py": """
            import pytest

            @pytest.mark.risk_channel("R4")
            def test_conflict_pair():
                assert True

            @pytest.mark.risk_channel("R4")
            def test_not_applicable():
                pytest.skip("no public id write entry")
        """,
    }


def _main(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = rm.main(argv)
    return code, out.getvalue(), err.getvalue()


def _run(suite: Path, *extra: str) -> tuple[int, dict[str, Any], str]:
    code, out, err = _main(["--suite", str(suite), "--quiet", *extra])
    return code, (json.loads(out) if out else {}), err


def _counts(report: dict[str, Any], channel: str) -> dict[str, Any]:
    row = report["channels"][channel]
    return {k: row[k] for k in ("cases", "passed", "failed", "known_gaps", "skipped")}


# --------------------------------------------------------------------------- baseline


def test_baseline_suite_is_green_and_counts_gaps(tmp_path: Path) -> None:
    """Scenario: 基线上运行."""

    suite = _suite(tmp_path / "suite", _green_files())
    code, report, _err = _run(suite)
    assert code == 0
    assert report["ok"] is True
    assert report["schema"] == "risk-matrix-report-v1"
    assert report["new_failures"] == []
    assert report["contract_errors"] == []
    assert _counts(report, "R1") == {
        "cases": 3,
        "passed": 3,
        "failed": 0,
        "known_gaps": 0,
        "skipped": 0,
    }
    assert _counts(report, "R3") == {
        "cases": 2,
        "passed": 1,
        "failed": 0,
        "known_gaps": 1,
        "skipped": 0,
    }
    assert _counts(report, "R4")["skipped"] == 1
    gaps = report["channels"]["R3"]["known_gap_list"]
    assert gaps == [{"id": gaps[0]["id"], "gap": "G3"}]
    assert gaps[0]["id"].endswith("test_r3.py::test_rewrite_blocked")
    # known gaps equal the strict-xfail tests in the suite
    for name in CHANNELS:
        row = report["channels"][name]
        assert row["known_gaps"] == row["declared_known_gaps"]
    assert report["totals"]["known_gaps"] == 2
    assert report["totals"]["cases"] == 10
    assert report["pytest_exit"] == 0
    assert all(row["status"] == "ran" for row in report["channels"].values())


def test_report_carries_no_test_data(tmp_path: Path) -> None:
    suite = _suite(tmp_path / "suite", _green_files(r2_fails=True))
    code, out, _err = _main(["--suite", str(suite), "--quiet"])
    assert code == 1
    assert _MARK not in out
    assert "leaked" not in out


def test_json_file_matches_stdout(tmp_path: Path) -> None:
    suite = _suite(tmp_path / "suite", _green_files())
    target = tmp_path / "deep" / "dir" / "report.json"
    code, out, _err = _main(["--suite", str(suite), "--quiet", "--json", str(target)])
    assert code == 0
    assert target.read_text(encoding="utf-8") == out
    assert not list(target.parent.glob("*.part"))


# --------------------------------------------------------------------------- new failures


def test_xpass_strict_is_a_new_failure_with_hint(tmp_path: Path) -> None:
    """Scenario: 已知缺口被修好."""

    suite = _suite(tmp_path / "suite", _green_files(gap_passes=True))
    code, report, err = _run(suite)
    assert code == 1
    assert report["ok"] is False
    [row] = report["new_failures"]
    assert row["kind"] == "xpass_strict"
    assert row["channel"] == "R3"
    assert row["id"].endswith("test_r3.py::test_rewrite_blocked")
    assert report["channels"]["R3"]["new_failures"] == [row["id"]]
    assert report["channels"]["R3"]["failed"] == 1
    assert report["channels"]["R3"]["known_gaps"] == 0
    assert any("remove its xfail" in hint for hint in report["hints"])
    assert "remove its xfail" in err


def test_plain_failure_is_listed(tmp_path: Path) -> None:
    suite = _suite(tmp_path / "suite", _green_files(r2_fails=True))
    code, report, _err = _run(suite)
    assert code == 1
    assert [(r["channel"], r["kind"]) for r in report["new_failures"]] == [("R2", "failed")]
    assert report["channels"]["R2"]["failed"] == 1


# --------------------------------------------------------------------------- channel switch


def test_disable_one_channel_keeps_other_counts(tmp_path: Path) -> None:
    """Scenario: 关闭一个通道."""

    suite = _suite(tmp_path / "suite", _green_files(r2_fails=True))
    code_all, full, _ = _run(suite)
    assert code_all == 1
    code, report, _err = _run(suite, "--disable", "R2", "--reason", "fixture drift, ticket 12")
    assert code == 0
    assert report["ok"] is True
    r2 = report["channels"]["R2"]
    assert r2["status"] == "disabled"
    assert r2["reason"] == "fixture drift, ticket 12"
    assert r2["deselected"] == 1
    assert r2["cases"] == 0
    assert report["disabled"] == [{"channel": "R2", "reason": "fixture drift, ticket 12"}]
    for name in ("R1", "R3", "R3b", "R4"):
        assert report["channels"][name] == full["channels"][name]


def test_disable_two_channels(tmp_path: Path) -> None:
    suite = _suite(tmp_path / "suite", _green_files())
    code, report, _ = _run(
        suite, "--disable", "R4", "--reason", "slow", "--disable", "R1", "--reason", "flaky"
    )
    assert code == 0
    assert report["disabled"] == [
        {"channel": "R1", "reason": "flaky"},
        {"channel": "R4", "reason": "slow"},
    ]


@pytest.mark.parametrize(
    "argv",
    [
        ["--disable", "R2"],
        ["--disable", "R2", "--reason", ""],
        ["--disable", "R2", "--reason", "   "],
        ["--reason", "why"],
        ["--disable", "R2", "--reason", "a", "--reason", "b"],
        ["--disable", "R2", "--disable", "R3", "--reason", "x"],
        ["--disable", "R9", "--reason", "x"],
        ["--disable", "r2", "--reason", "x"],
        ["--disable", "R2", "--reason", "x", "--disable", "R2", "--reason", "y"],
        ["--disable", "R2", "--reason", "x" * 501],
        [arg for ch in CHANNELS for arg in ("--disable", ch, "--reason", "x")],
        ["--timeout", "0"],
        ["--bogus"],
    ],
)
def test_usage_errors(argv: list[str], tmp_path: Path) -> None:
    code, out, err = _main(["--suite", str(tmp_path), *argv])
    assert code == 2
    assert out == ""
    assert "usage error" in err


def test_default_timeout_is_two_hours() -> None:
    """Loaded runs took 2766 s (py3.14) / 2399 s (py3.11) vs 3600 s (M-2)."""

    assert rm.DEFAULT_TIMEOUT == 7200.0
    assert rm._parser().parse_args([]).timeout == 7200.0


@pytest.mark.parametrize(
    ("extra", "expected"),
    [([], 7200.0), (["--timeout", "3600"], 3600.0), (["--timeout", "0.5"], 0.5)],
)
def test_timeout_reaches_run_suite(
    extra: list[str], expected: float, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[float] = []

    def fake_run_suite(suite: Path, disabled: Any, *, timeout: float, quiet: bool) -> Any:
        seen.append(timeout)
        raise RuntimeError("pytest_timeout")

    monkeypatch.setattr(rm, "run_suite", fake_run_suite)
    code, out, err = _main(["--suite", str(tmp_path), "--quiet", *extra])
    assert seen == [expected]
    assert code == rm.EXIT_RUNNER
    assert out == ""
    assert "risk matrix: pytest_timeout" in err


def test_explicit_timeout_stops_a_slow_child(tmp_path: Path) -> None:
    suite = _suite(
        tmp_path / "suite",
        {
            "test_slow.py": """
                import time

                import pytest

                @pytest.mark.risk_channel("R1")
                def test_slow():
                    time.sleep(30)
            """
        },
    )
    code, out, err = _main(["--suite", str(suite), "--quiet", "--timeout", "1"])
    assert code == rm.EXIT_RUNNER
    assert out == ""
    assert "risk matrix: pytest_timeout" in err


# --------------------------------------------------------------------------- contract


_CONTRACT_FILES = {
    "test_bad.py": """
        import pytest
        from gap_support import GapAssertionError

        def test_no_channel():
            assert True

        @pytest.mark.risk_channel("R1")
        @pytest.mark.risk_channel("R2")
        def test_two_channels():
            assert True

        @pytest.mark.risk_channel("R9")
        def test_unknown_channel():
            assert True

        @pytest.mark.risk_channel(channel="R1")
        def test_marker_kwarg():
            assert True

        @pytest.mark.risk_channel("R1")
        @pytest.mark.xfail(raises=GapAssertionError, reason="known gap G1; closed by fix-x")
        def test_not_strict():
            assert False

        @pytest.mark.risk_channel("R1")
        @pytest.mark.xfail(strict=True, reason="flaky, see later")
        def test_bad_reason():
            assert False

        @pytest.mark.risk_channel("R1")
        @pytest.mark.xfail(True, strict=True, reason="known gap G1; closed by fix-x")
        def test_conditional():
            assert False

        @pytest.mark.risk_channel("R1")
        @pytest.mark.xfail(strict=True, run=False, reason="known gap G1; closed by fix-x")
        def test_run_false():
            assert False

        @pytest.mark.risk_channel("R2")
        @pytest.mark.xfail(
            strict=True, raises=GapAssertionError, reason="known gap G4; closed by later"
        )
        def test_gap_import_error():
            import memfw_no_such_module_zz  # noqa: F401

        @pytest.mark.risk_channel("R2")
        @pytest.mark.xfail(strict=True, reason="known gap G4; closed by later")
        def test_missing_raises():
            assert False, "an ordinary precondition, not the gap"

        @pytest.mark.risk_channel("R2")
        @pytest.mark.xfail(strict=True, raises=AssertionError, reason="known gap G4; later")
        def test_wrong_raises():
            assert False

        @pytest.mark.risk_channel("R2")
        @pytest.mark.xfail(
            strict=True, raises=(GapAssertionError,), reason="known gap G4; later"
        )
        def test_tuple_raises():
            raise GapAssertionError("gap")

        @pytest.fixture
        def broken():
            raise RuntimeError("setup broke")

        @pytest.mark.risk_channel("R3")
        def test_setup_error(broken):
            assert True

        @pytest.mark.risk_channel("R3b")
        def test_imperative_xfail():
            pytest.xfail("not declared")

        @pytest.mark.risk_channel("R3")
        @pytest.mark.risk_channel("R3")
        def test_same_channel_twice():
            assert True
    """,
    "test_broken_module.py": "def oops(:\n",
}


def test_contract_violations_turn_the_report_red(tmp_path: Path) -> None:
    suite = _suite(tmp_path / "suite", _CONTRACT_FILES)
    code, report, _err = _run(suite)
    assert code == 1
    problems = {(row["id"].split("::")[-1], row["problem"]) for row in report["contract_errors"]}
    assert problems == {
        ("test_no_channel", "no_channel"),
        ("test_two_channels", "multiple_channels"),
        ("test_unknown_channel", "unknown_channel"),
        ("test_marker_kwarg", "channel_marker_shape"),
        ("test_not_strict", "xfail_not_strict"),
        ("test_bad_reason", "xfail_reason"),
        ("test_conditional", "xfail_conditional"),
        ("test_run_false", "xfail_run_false"),
        ("test_missing_raises", "xfail_missing_raises"),
        ("test_wrong_raises", "xfail_wrong_raises"),
        ("test_tuple_raises", "xfail_wrong_raises"),
        ("test_same_channel_twice", "channel_marker_repeated"),
        ("R4", "empty_channel"),
    }
    kinds = {row["id"].split("::")[-1]: row["kind"] for row in report["new_failures"]}
    assert kinds["test_no_channel"] == "contract:no_channel"
    assert kinds["test_not_strict"] == "contract:xfail_not_strict"
    assert kinds["test_run_false"] == "contract:xfail_run_false"
    # raises=GapAssertionError: pytest reports the ImportError as a failure.
    assert kinds["test_gap_import_error"] == "failed"
    assert kinds["test_missing_raises"] == "contract:xfail_missing_raises"
    assert kinds["test_wrong_raises"] == "contract:xfail_wrong_raises"
    assert kinds["test_same_channel_twice"] == "contract:channel_marker_repeated"
    assert kinds["test_setup_error"] == "error"
    assert kinds["test_imperative_xfail"] == "undeclared_xfail"
    assert any(kind == "collection_error" for kind in kinds.values())
    assert report["channels"]["R4"]["status"] == "empty"
    assert report["unassigned"]["cases"] == 4
    # a repeated same-value marker keeps its channel and fails there
    assert "test_same_channel_twice" in [
        i.split("::")[-1] for i in report["channels"]["R3"]["new_failures"]
    ]
    assert report["channels"]["R2"]["known_gaps"] == 0


def test_missing_suite_is_runner_error(tmp_path: Path) -> None:
    code, out, err = _main(["--suite", str(tmp_path / "nope")])
    assert (code, out) == (3, "")
    assert "suite_missing" in err


# --------------------------------------------------------------------------- pure parts


def _rec(phases: dict[str, dict[str, Any]], gap: str | None = None) -> dict[str, Any]:
    return {"channel": "R1", "gap": gap, "problems": [], "phases": phases}


def _ok(**extra: Any) -> dict[str, Any]:
    return {
        "outcome": "passed",
        "wasxfail": False,
        "xpass_strict": False,
        "exception": None,
        **extra,
    }


@pytest.mark.parametrize(
    ("record", "expected"),
    [
        (_rec({"setup": _ok(), "call": _ok(), "teardown": _ok()}), "passed"),
        (_rec({"setup": _ok(outcome="skipped"), "teardown": _ok()}), "skipped"),
        (
            _rec(
                {
                    "setup": _ok(),
                    "call": _ok(outcome="skipped", wasxfail=True, exception="gap_assertion"),
                    "teardown": _ok(),
                },
                gap="G1",
            ),
            "known_gap",
        ),
        (
            _rec(
                {
                    "setup": _ok(),
                    "call": _ok(outcome="skipped", wasxfail=True, exception="assertion"),
                    "teardown": _ok(),
                },
                gap="G1",
            ),
            "xfail_not_gap_assertion",
        ),
        (
            _rec(
                {
                    "setup": _ok(),
                    "call": _ok(outcome="skipped", wasxfail=True, exception="error"),
                    "teardown": _ok(),
                },
                gap="G1",
            ),
            "xfail_not_assertion",
        ),
        (
            _rec(
                {
                    "setup": _ok(),
                    "call": _ok(outcome="failed", xpass_strict=True),
                    "teardown": _ok(),
                },
                gap="G1",
            ),
            "xpass_strict",
        ),
        (_rec({"setup": _ok(), "call": _ok(wasxfail=True), "teardown": _ok()}), "xpass"),
        (
            _rec({"setup": _ok(), "call": _ok(), "teardown": _ok(outcome="failed")}),
            "error",
        ),
        (_rec({"setup": _ok()}), "not_run"),
        (
            _rec({"setup": _ok(outcome="skipped", wasxfail=True, exception="assertion")}, "G1"),
            "xfail_outside_call",
        ),
        (
            _rec(
                {
                    "setup": _ok(),
                    "call": _ok(outcome="skipped", wasxfail=True, exception="assertion"),
                    "teardown": _ok(outcome="skipped", wasxfail=True, exception="error"),
                },
                gap="G1",
            ),
            "xfail_outside_call",
        ),
        (_rec({"setup": _ok(), "call": _ok(repeated=True), "teardown": _ok()}), "repeated_report"),
        (_rec({"setup": _ok(outcome="skipped"), "teardown": _ok()}, gap="G2"), "known_gap_skipped"),
        (_rec({}), "not_run"),
    ],
)
def test_classify(record: dict[str, Any], expected: str) -> None:
    assert rm.classify(record) == expected


def test_build_report_without_elapsed_is_deterministic() -> None:
    raw = {
        "schema": "risk-matrix-raw-v1",
        "items": {
            f"t.py::test_{name}": _rec({"setup": _ok(), "call": _ok(), "teardown": _ok()})
            | {"channel": name}
            for name in CHANNELS
        },
        "collection_errors": [],
        "deselected": {name: 0 for name in CHANNELS},
        "exitstatus": 0,
    }
    first = rm.build_report(raw, {}, suite="s")
    second = rm.build_report(json.loads(json.dumps(raw)), {}, suite="s")
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    assert "elapsed_seconds" not in first
    assert first["ok"] is True


def test_plugin_is_inert_without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(rm.ENV_OUT, raising=False)

    class _Boom:
        def __getattr__(self, name: str) -> Any:
            raise AssertionError("config touched")

    rm.pytest_configure(_Boom())


def test_child_env_drops_proxies_and_addopts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.invalid:1")
    monkeypatch.setenv("PYTEST_ADDOPTS", "-n 4")
    env = rm._child_env(tmp_path / "raw.json", {"R4": "x", "R1": "y"})
    assert "HTTPS_PROXY" not in env
    assert "PYTEST_ADDOPTS" not in env
    assert env[rm.ENV_DISABLED] == "R1,R4"


# ---------------------------------------------------------------- fail-closed paths (D6 review)


_HIDING_FILES = {
    "test_hide.py": f"""
        import pytest
        from gap_support import GapAssertionError

        # A gap assertion raised by a fixture still matches raises=; it must
        # not count as the known gap outside the call phase.
        @pytest.fixture
        def setup_asserts():
            raise GapAssertionError("fixture broke")

        @pytest.fixture
        def teardown_breaks():
            yield
            raise GapAssertionError("teardown broke")

        @pytest.mark.risk_channel("R1")
        @{_GAP.format(n=1)}
        def test_setup_assert_gap(setup_asserts):
            raise GapAssertionError("gap")

        @pytest.mark.risk_channel("R1")
        @{_GAP.format(n=1)}
        def test_teardown_error_masked(teardown_breaks):
            raise GapAssertionError("gap")

        @pytest.mark.risk_channel("R1")
        @{_GAP.format(n=1)}
        def test_imperative_xfail_in_gap():
            pytest.xfail("not the assertion")

        @pytest.mark.risk_channel("R1")
        def test_r1_ok():
            assert True

        @pytest.mark.risk_channel("R2")
        def test_r2_ok():
            assert True

        @pytest.mark.risk_channel("R3")
        def test_r3_ok():
            assert True

        @pytest.mark.risk_channel("R3b")
        @{_GAP.format(n=2)}
        def test_gap_skipped():
            pytest.skip("not today")

        @pytest.mark.risk_channel("R3b")
        def test_r3b_ok():
            assert True

        @pytest.mark.risk_channel("R4")
        @pytest.mark.skipif(True, reason="whole channel skipped")
        def test_r4_all_skipped():
            assert True

        @pytest.mark.risk_channel("R2")
        @pytest.mark.parametrize("body", ["secret body {_MARK} of a memory", "plain-id"])
        def test_param_data(body):
            assert body == "plain-id"
    """,
    "test_modskip.py": """
        import pytest

        pytest.skip("module gone", allow_module_level=True)

        @pytest.mark.risk_channel("R2")
        def test_never_seen():
            assert False
    """,
}


def test_hiding_paths_turn_red(tmp_path: Path) -> None:
    suite = _suite(tmp_path / "suite", _HIDING_FILES)
    try:
        expected_suite = suite.resolve().relative_to(rm.REPO).as_posix()
    except ValueError:
        expected_suite = "<external>"
    code, out, _err = _main(["--suite", str(suite), "--quiet"])
    assert code == 1
    assert _MARK not in out
    assert str(suite) not in out
    report = json.loads(out)
    kinds = {
        row["id"].split("::")[-1].rsplit("/", 1)[-1]: row["kind"] for row in report["new_failures"]
    }
    assert kinds["test_setup_assert_gap"] == "xfail_outside_call"
    assert kinds["test_teardown_error_masked"] == "xfail_outside_call"
    assert kinds["test_imperative_xfail_in_gap"] == "xfail_not_assertion"
    assert kinds["test_gap_skipped"] == "known_gap_skipped"
    assert kinds["test_modskip.py"] == "module_skipped"
    assert kinds["test_param_data[p0]"] == "failed"
    assert "test_param_data[p1]" not in kinds
    assert report["channels"]["R1"]["known_gaps"] == 0
    assert report["channels"]["R4"]["status"] == "all_skipped"
    assert {"id": "R4", "problem": "all_skipped"} in report["contract_errors"]
    assert report["suite"] == expected_suite


def test_rerun_that_hides_a_failure_is_red(tmp_path: Path) -> None:
    conftest = _CONFTEST + textwrap.dedent(
        """
        from _pytest.runner import runtestprotocol

        def pytest_runtest_protocol(item, nextitem):
            item.ihook.pytest_runtest_logstart(nodeid=item.nodeid, location=item.location)
            reports = runtestprotocol(item, nextitem=nextitem, log=False)
            if any(r.failed for r in reports):
                reports = runtestprotocol(item, nextitem=nextitem, log=False)
            for r in reports:
                item.ihook.pytest_runtest_logreport(report=r)
            item.ihook.pytest_runtest_logfinish(nodeid=item.nodeid, location=item.location)
            return True
        """
    )
    files = _green_files()
    files["test_flaky.py"] = """
        import pytest

        RUNS = []

        @pytest.mark.risk_channel("R1")
        def test_flaky():
            RUNS.append(1)
            assert len(RUNS) > 1
    """
    suite = _suite(tmp_path / "suite", files)
    (suite / "conftest.py").write_text(conftest, encoding="utf-8")
    code, report, _err = _run(suite)
    assert code == 1
    assert report["ok"] is False
    kinds = {row["id"].split("::")[-1]: row["kind"] for row in report["new_failures"]}
    assert kinds.get("test_flaky") == "repeated_report"


def test_repeated_marker_in_a_disabled_channel_is_a_note_not_a_run(tmp_path: Path) -> None:
    files = _green_files()
    files["test_r2_twice.py"] = """
        import pytest

        pytestmark = pytest.mark.risk_channel("R2")

        @pytest.mark.risk_channel("R2")
        def test_twice():
            assert False
    """
    suite = _suite(tmp_path / "suite", files)
    code, report, _err = _run(suite)
    assert code == 1
    assert [(r["id"].split("::")[-1], r["channel"], r["kind"]) for r in report["new_failures"]] == [
        ("test_twice", "R2", "contract:channel_marker_repeated")
    ]
    code, report, _err = _run(suite, "--disable", "R2", "--reason", "maint")
    assert code == 0
    assert report["channels"]["R2"]["deselected"] == 2
    notes = report["channels"]["R2"]["contract_notes"]
    assert [(n["id"].split("::")[-1], n["problem"]) for n in notes] == [
        ("test_twice", "channel_marker_repeated")
    ]


def test_disabled_channel_lists_its_marker_problems(tmp_path: Path) -> None:
    files = _green_files()
    files["test_r2_bad.py"] = """
        import pytest

        @pytest.mark.risk_channel("R2")
        @pytest.mark.xfail(reason="known gap G4; closed by later")
        def test_not_strict_but_disabled():
            assert False
    """
    suite = _suite(tmp_path / "suite", files)
    code, report, _err = _run(suite, "--disable", "R2", "--reason", "maintenance")
    assert code == 0
    notes = report["channels"]["R2"]["contract_notes"]
    assert [(n["id"].split("::")[-1], n["problem"]) for n in notes] == [
        ("test_not_strict_but_disabled", "xfail_not_strict")
    ]


@pytest.mark.parametrize(
    "argv",
    [
        ["--disable", "R2", "--quiet", "--reason", "maint"],
        ["--dis", "R2", "--rea", "maint"],
        ["--reason=x", "--disable", "R2"],
    ],
)
def test_reason_must_follow_disable(argv: list[str], tmp_path: Path) -> None:
    code, out, err = _main(["--suite", str(tmp_path), *argv])
    assert (code, out) == (2, "")
    assert "usage error" in err


def test_equals_forms_are_accepted(tmp_path: Path) -> None:
    suite = _suite(tmp_path / "suite", _green_files())
    code, report, _err = _run(suite, "--disable=R4", "--reason=slow box")
    assert code == 0
    assert report["disabled"] == [{"channel": "R4", "reason": "slow box"}]


def test_json_to_a_directory_fails_without_path_or_traceback(tmp_path: Path) -> None:
    suite = _suite(tmp_path / "suite", _green_files())
    target = tmp_path / "jdir"
    target.mkdir()
    code, out, err = _main(["--suite", str(suite), "--quiet", "--json", str(target)])
    assert code == 3
    assert json.loads(out)["ok"] is True  # the report itself still reached stdout
    assert err.strip().endswith("json_write_failed")
    assert "Traceback" not in err and str(tmp_path) not in err


def test_relative_suite_resolves_against_caller(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _suite(tmp_path / "suite", _green_files())
    monkeypatch.chdir(tmp_path)
    code, report, _err = _run(Path("suite"))
    assert code == 0
    assert report["totals"]["cases"] == 10


def test_public_ids_number_parameters_in_collection_order() -> None:
    raw = [
        "t.py::test_a[ZX-MARK-01]",
        "t.py::test_plain",
        "t.py::test_a[some body text]",
        "t.py::C::test_b[3.5]",
        "dir[x]/t.py::test_c[a::b]]",
        "t.py::test_a[null-R1]",
    ]
    assert rm.public_ids(raw) == {
        "t.py::test_a[ZX-MARK-01]": "t.py::test_a[p0]",
        "t.py::test_plain": "t.py::test_plain",
        "t.py::test_a[some body text]": "t.py::test_a[p1]",
        "t.py::C::test_b[3.5]": "t.py::C::test_b[p0]",
        "dir[x]/t.py::test_c[a::b]]": "dir[x]/t.py::test_c[p0]",
        "t.py::test_a[null-R1]": "t.py::test_a[p2]",
    }
    assert rm.scrub_id("t.py") == "t.py"
    assert rm.scrub_id("t.py::test_a[ZX-MARK-01]") == "t.py::test_a[p]"


def test_public_ids_sort_numerically() -> None:
    items = {
        f"t.py::test_a[p{i}]": _rec({"setup": _ok(), "call": _ok(), "teardown": _ok()})
        for i in (10, 2, 0)
    }
    items.update(
        {
            f"t.py::test_{name}": _rec({"setup": _ok(), "call": _ok(), "teardown": _ok()})
            | {"channel": name}
            for name in CHANNELS
            if name != "R1"
        }
    )
    for key in list(items):
        if "[p" in key:
            items[key] = items[key] | {"phases": {"setup": _ok(), "call": _ok(outcome="failed")}}
    report = rm.build_report({"items": items, "exitstatus": 1}, {}, suite="s")
    assert [row["id"] for row in report["new_failures"]] == [
        "t.py::test_a[p0]",
        "t.py::test_a[p2]",
        "t.py::test_a[p10]",
    ]


_PARAM_MARKS = ("ZX-MARK-01", "ZX-BODY-TEXT", "zx_note.7")


def test_parameter_values_never_reach_the_report(tmp_path: Path) -> None:
    """I2: whatever the parameter id looks like, failures, skips and known gaps
    show ``[p<n>]`` only. ``ZX-MARK-01`` passes the old character whitelist."""

    gap = _GAP.format(n=4)
    files = _green_files()
    files["test_params.py"] = f"""
        import pytest
        from gap_support import GapAssertionError

        @pytest.mark.risk_channel("R2")
        @pytest.mark.parametrize("value", ["{_PARAM_MARKS[0]}", "ok-{_PARAM_MARKS[2]}"])
        def test_fails(value):
            assert value.startswith("ok-")

        @pytest.mark.risk_channel("R2")
        @pytest.mark.parametrize("value", ["{_PARAM_MARKS[1]}"])
        def test_skips(value):
            pytest.skip("not here")

        @pytest.mark.risk_channel("R2")
        @{gap}
        @pytest.mark.parametrize("value", ["{_PARAM_MARKS[2]}", "{_MARK} body"])
        def test_gap(value):
            raise GapAssertionError(value)
    """
    suite = _suite(tmp_path / "suite", files)
    target = tmp_path / "report.json"
    code, out, _err = _main(["--suite", str(suite), "--quiet", "--json", str(target)])
    assert code == 1
    for text in (out, target.read_text(encoding="utf-8")):
        for mark in (*_PARAM_MARKS, _MARK, "body"):
            assert mark not in text
    report = json.loads(out)
    r2 = report["channels"]["R2"]
    tail = [row["id"].split("::")[-1] for row in report["new_failures"]]
    assert tail == ["test_fails[p0]"]
    assert [i.split("::")[-1] for i in r2["skipped_list"]] == ["test_skips[p0]"]
    assert [row["id"].split("::")[-1] for row in r2["known_gap_list"]] == [
        "test_gap[p0]",
        "test_gap[p1]",
    ]
    assert r2["passed"] == 2  # test_remember_only_candidate and test_fails[p1]


def test_parameter_ids_are_stable_when_a_channel_is_disabled(tmp_path: Path) -> None:
    files = _green_files()
    files["test_params.py"] = """
        import pytest

        @pytest.mark.parametrize(
            "channel",
            [pytest.param("R2", marks=pytest.mark.risk_channel("R2")),
             pytest.param("R4", marks=pytest.mark.risk_channel("R4"))],
        )
        def test_mixed(channel):
            assert channel != "R4"
    """
    suite = _suite(tmp_path / "suite", files)
    _code, full, _ = _run(suite)
    _code, part, _ = _run(suite, "--disable", "R2", "--reason", "x")
    assert [row["id"].split("::")[-1] for row in full["new_failures"]] == ["test_mixed[p1]"]
    assert full["new_failures"] == part["new_failures"]


def test_missing_raises_with_plain_precondition_failure_is_red(tmp_path: Path) -> None:
    """I1 regression: strict xfail without ``raises=`` and an ordinary assert
    used to count as a known gap and exit 0."""

    files = _green_files()
    files["test_r1_gap.py"] = """
        import pytest

        @pytest.mark.risk_channel("R1")
        @pytest.mark.xfail(strict=True, reason="known gap G1; closed by fix-x")
        def test_precondition_breaks():
            assert False, "fixture data missing"
    """
    suite = _suite(tmp_path / "suite", files)
    code, report, _err = _run(suite)
    assert code == 1
    assert report["ok"] is False
    assert report["channels"]["R1"]["known_gaps"] == 0
    [row] = [r for r in report["new_failures"] if r["id"].endswith("test_precondition_breaks")]
    assert (row["channel"], row["kind"]) == ("R1", "contract:xfail_missing_raises")
    assert {"id": row["id"], "problem": "xfail_missing_raises"} in report["contract_errors"]


def test_exit_one_with_green_records_is_red() -> None:
    raw = {
        "items": {
            f"t.py::test_{name}": _rec({"setup": _ok(), "call": _ok(), "teardown": _ok()})
            | {"channel": name}
            for name in CHANNELS
        },
        "exitstatus": 1,
    }
    report = rm.build_report(raw, {}, suite="s")
    assert report["ok"] is False
    assert {"id": "pytest", "problem": "pytest_exit_mismatch"} in report["contract_errors"]


def test_child_env_disables_plugin_autoload(tmp_path: Path) -> None:
    assert rm._child_env(tmp_path / "raw.json", {})["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] == "1"


def test_subtests_are_counted_not_repeated(tmp_path: Path) -> None:
    files = _green_files()
    files["test_sub.py"] = """
        import unittest

        import pytest

        @pytest.mark.risk_channel("R1")
        def test_subtests_all_pass(subtests):
            for i in range(2):
                with subtests.test(i=i):
                    assert True

        @pytest.mark.risk_channel("R1")
        class TestUnit(unittest.TestCase):
            def test_sub(self):
                for i in range(2):
                    with self.subTest(i=i):
                        self.assertTrue(True)
    """
    suite = _suite(tmp_path / "suite", files)
    code, report, _err = _run(suite)
    assert code == 0, report["new_failures"]
    assert report["channels"]["R1"]["passed"] == 5
    files["test_sub_fail.py"] = """
        import pytest

        @pytest.mark.risk_channel("R2")
        def test_one_subtest_fails(subtests):
            with subtests.test(i=0):
                assert True
            with subtests.test(i=1):
                assert False
    """
    suite = _suite(tmp_path / "suite2", files)
    code, report, _err = _run(suite)
    assert code == 1
    kinds = {row["id"].split("::")[-1]: row["kind"] for row in report["new_failures"]}
    # pytest 9 also fails the test's own call when a subtest failed.
    assert kinds["test_one_subtest_fails"] in {"failed", "subtest_failed"}
    assert len(kinds) == 1


def test_raises_gap_assertion_contract(tmp_path: Path) -> None:
    """Tester contract (rev46): ``xfail(strict=True, raises=GapAssertionError)``.

    Only a ``GapAssertionError`` counts as the known gap. A fixture fault, a
    runtime error or a plain ``AssertionError`` in such a test is a new
    failure, never a known gap.
    """

    gap = (
        "pytest.mark.xfail(strict=True, raises=GapAssertionError, "
        'reason="known gap G5; closed by add-fleet-recall-labels")'
    )
    files = _green_files()
    files["test_gap_raises.py"] = f"""
        import pytest

        class GapAssertionError(AssertionError):
            pass

        @pytest.fixture
        def broken():
            raise RuntimeError("{_MARK}")

        @pytest.mark.risk_channel("R4")
        @{gap}
        def test_gap_holds():
            raise GapAssertionError("{_MARK}")

        @pytest.mark.risk_channel("R4")
        @{gap}
        def test_gap_runtime_error():
            raise RuntimeError("{_MARK}")

        @pytest.mark.risk_channel("R4")
        @{gap}
        def test_gap_plain_assert():
            assert False, "{_MARK}"

        @pytest.mark.risk_channel("R4")
        @{gap}
        def test_gap_fixture_fault(broken):
            raise GapAssertionError("{_MARK}")
    """
    suite = _suite(tmp_path / "suite", files)
    code, out, _err = _main(["--suite", str(suite), "--quiet"])
    assert code == 1
    assert _MARK not in out
    report = json.loads(out)
    kinds = {row["id"].split("::")[-1]: row["kind"] for row in report["new_failures"]}
    assert kinds == {
        "test_gap_runtime_error": "failed",
        "test_gap_plain_assert": "failed",
        "test_gap_fixture_fault": "error",
    }
    r4 = report["channels"]["R4"]
    assert [row["gap"] for row in r4["known_gap_list"] if row["id"].endswith("test_gap_holds")] == [
        "G5"
    ]

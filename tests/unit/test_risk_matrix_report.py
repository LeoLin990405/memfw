"""Unit tests for ``python -m eval.risk_matrix`` (add-risk-test-matrix D2/D3).

Requirement: 矩阵报告; Requirement: 通道开关

The tester's real suite is written in parallel, so these tests build small
stand-in suites under ``tmp_path`` that follow the three-party contract
(``risk_channel`` marker, ``known gap G<n>`` strict xfail reasons) and run the
reporter on them through ``--suite``. Everything is synthetic.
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

_GAP = 'pytest.mark.xfail(strict=True, reason="known gap G{n}; closed by fix-x")'


def _suite(root: Path, files: dict[str, str]) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "conftest.py").write_text(_CONFTEST, encoding="utf-8")
    for name, body in files.items():
        (root / name).write_text(textwrap.dedent(body), encoding="utf-8")
    return root


def _green_files(gap_passes: bool = False, r2_fails: bool = False) -> dict[str, str]:
    gap_body = "assert True" if gap_passes else f'assert "{_MARK}" == "clean", "{_MARK} leaked"'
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

            @pytest.mark.risk_channel("R3b")
            @{_GAP.format(n=2)}
            def test_lesson_private():
                assert False, "{_MARK}"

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


# --------------------------------------------------------------------------- contract


_CONTRACT_FILES = {
    "test_bad.py": """
        import pytest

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
        @pytest.mark.xfail(reason="known gap G1; closed by fix-x")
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
        @pytest.mark.xfail(strict=True, reason="known gap G4; closed by later")
        def test_gap_import_error():
            import memfw_no_such_module_zz  # noqa: F401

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
        def test_same_channel_twice_is_fine():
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
        ("R4", "empty_channel"),
    }
    kinds = {row["id"].split("::")[-1]: row["kind"] for row in report["new_failures"]}
    assert kinds["test_no_channel"] == "contract:no_channel"
    assert kinds["test_not_strict"] == "contract:xfail_not_strict"
    assert kinds["test_run_false"] == "contract:xfail_run_false"
    assert kinds["test_gap_import_error"] == "xfail_not_assertion"
    assert kinds["test_setup_error"] == "error"
    assert kinds["test_imperative_xfail"] == "undeclared_xfail"
    assert any(kind == "collection_error" for kind in kinds.values())
    assert "test_same_channel_twice_is_fine" not in kinds
    assert report["channels"]["R4"]["status"] == "empty"
    assert report["unassigned"]["cases"] == 4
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
                    "call": _ok(outcome="skipped", wasxfail=True, exception="assertion"),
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

"""``backend_not_in_use``: ``memfw status --full`` agrees with ``conversations status``."""

from __future__ import annotations

import json
import sys
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from typer.testing import CliRunner

from memfw.cli import app as cli_app
from memfw.conversations.worker import PROMPT_VERSION, RunReport, WorkState, backend_in_use
from memfw.core.repository import Repository
from memfw.ports.models import BackendUnavailable, ModelReply
from tests._status_budget import ROOMY_BUDGET

MODULE = "memfw_parity_fakeback"
SPEC = f"{MODULE}:factory"
MODEL = "parity-model"


class _Backend:
    name = MODEL
    local = True

    def run(self, task: str, data: dict[str, Any], *, max_tokens: int) -> ModelReply:
        return ModelReply("x")


@pytest.fixture
def fake_backend(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    module = types.ModuleType(MODULE)
    module.factory = lambda options=None: _Backend()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, MODULE, module)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    for name in ("XDG_DATA_HOME", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        monkeypatch.delenv(name, raising=False)


def _vault(tmp_path: Path, expect: str) -> tuple[Path, WorkState]:
    root = tmp_path / "vault"
    Repository(root).init()
    work = WorkState(tmp_path / "state" / "w.sqlite")
    config = yaml.safe_load((root / "vault.yaml").read_text(encoding="utf-8")) or {}
    config["conversation_worker"] = {"state_path": str(work.path)}
    config["conversations"] = {"backend": SPEC, "expect_backend": expect}
    (root / "vault.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    return root, work


def _seed(work: WorkState, *, earlier: bool, latest: str, summary: bool) -> None:
    now = datetime.now(UTC)
    with work.open() as connection:
        if summary:
            connection.execute(
                "INSERT INTO summaries (app, session_id, chunk_start, chunk_end, prompt_version,"
                " model, summary, created_at) VALUES ('a', 's', 0, 1, ?, ?, 'x', ?)",
                (PROMPT_VERSION, MODEL, (now - timedelta(hours=1)).isoformat()),
            )
        if earlier:
            report = RunReport(backend=MODEL, jobs={"chunk_summary:done": 1}).as_dict()
            report["backend_spec"] = SPEC
            stamp = (now - timedelta(hours=2)).isoformat()
            connection.execute(
                "INSERT INTO runs VALUES (?, ?, ?, 'ok', ?)",
                ("run-00000000000a", stamp, stamp, json.dumps(report)),
            )
        stamp = (now - timedelta(minutes=1)).isoformat()
        if latest == "running":
            connection.execute(
                "INSERT INTO runs (run_id, started_at, status, report)"
                " VALUES ('run-00000000000b', ?, 'running', ?)",
                (stamp, json.dumps({"backend": MODEL, "backend_spec": SPEC})),
            )
        elif latest == "degraded":
            report = RunReport(
                backend=MODEL,
                status="degraded",
                stopped="backend_unavailable",
                errors={"backend_http_503": 1},
            ).as_dict()
            report["backend_spec"] = SPEC
            connection.execute(
                "INSERT INTO runs VALUES ('run-00000000000b', ?, ?, 'degraded', ?)",
                (stamp, stamp, json.dumps(report)),
            )


def _verdicts(root: Path) -> tuple[bool, bool]:
    runner = CliRunner()
    plain = runner.invoke(cli_app, ["conversations", "status", "--root", str(root)])
    assert plain.exit_code in (0, 1), plain.output
    status = json.loads(plain.output)
    plain_flag = status.get("degraded") == "backend_not_in_use"
    assert plain.exit_code == int(plain_flag or bool(status.get("worker_starved")))
    full = runner.invoke(
        cli_app, ["status", "--full", "--json", *ROOMY_BUDGET, "--root", str(root)],
    )
    segment = json.loads(full.output)["segments"]["conversations"]
    return plain_flag, "backend_not_in_use" in segment["reasons"]


@pytest.mark.usefixtures("fake_backend")
@pytest.mark.parametrize("expect", [MODEL, SPEC])
@pytest.mark.parametrize("latest", ["ok", "running", "degraded"])
@pytest.mark.parametrize("summary", [True, False])
def test_both_commands_reach_the_same_verdict(
    tmp_path: Path, expect: str, latest: str, summary: bool
) -> None:
    root, work = _vault(tmp_path, expect)
    _seed(work, earlier=True, latest=latest, summary=summary)
    assert _verdicts(root) == (not summary, not summary)


@pytest.mark.usefixtures("fake_backend")
@pytest.mark.parametrize("expect", [MODEL, SPEC])
def test_a_first_run_still_running_counts_as_in_use(tmp_path: Path, expect: str) -> None:
    root, work = _vault(tmp_path, expect)
    _seed(work, earlier=False, latest="running", summary=True)
    assert _verdicts(root) == (False, False)


@pytest.mark.usefixtures("fake_backend")
def test_a_different_expected_backend_is_not_in_use(tmp_path: Path) -> None:
    root, work = _vault(tmp_path, "other-model")
    _seed(work, earlier=True, latest="running", summary=True)
    assert _verdicts(root) == (True, True)


def test_backend_in_use_needs_a_name_match_and_a_recent_summary() -> None:
    assert backend_in_use("m", {"m", "x:factory"}, 1)
    assert not backend_in_use("m", {"x:factory"}, 1)
    assert not backend_in_use("m", {"m"}, 0)


# --- r5 pre-review: inputs, not only the rule, must match -----------------------


class _TagBackend(_Backend):
    prompt_version = "conv-v2"


def _insert(work: WorkState, *, summaries: list[tuple[str, str]], runs: list[dict[str, Any]]):
    now = datetime.now(UTC)
    with work.open() as connection:
        for index, (model, version) in enumerate(summaries):
            connection.execute(
                "INSERT INTO summaries (app, session_id, chunk_start, chunk_end, prompt_version,"
                " model, summary, created_at) VALUES ('a', 's', ?, ?, ?, ?, 'x', ?)",
                (index, index + 1, version, model, (now - timedelta(hours=1)).isoformat()),
            )
        for index, extra in enumerate(runs):
            report = RunReport(backend=MODEL).as_dict()
            report.update(extra)
            stamp = (now - timedelta(minutes=30 - index)).isoformat()
            connection.execute(
                "INSERT INTO runs VALUES (?, ?, ?, 'ok', ?)",
                (f"run-0000000001{index:02d}", stamp, stamp, json.dumps(report)),
            )


@pytest.mark.usefixtures("fake_backend")
@pytest.mark.parametrize(
    ("summaries", "runs", "expected"),
    [
        pytest.param(
            [("old-model", PROMPT_VERSION)], [{"backend_spec": SPEC}], False,
            id="a-switched-backend-summaries-of-another-model",
        ),
        pytest.param(
            [(MODEL, PROMPT_VERSION)], [{}], False,
            id="b-report-without-backend-spec",
        ),
        pytest.param(
            [(MODEL, "conv-v2")], [{"backend_spec": SPEC, "prompt_version": PROMPT_VERSION}], True,
            id="d-only-another-prompt-version-in-24h",
        ),
        pytest.param(
            [(MODEL, PROMPT_VERSION)],
            [{"backend_spec": SPEC}, {"backend": "x", "backend_spec": "other_module:factory"}],
            False,
            id="e-latest-run-from-another-spec",
        ),
    ],
)
def test_both_commands_use_the_same_inputs(
    tmp_path: Path, summaries: list[tuple[str, str]], runs: list[dict[str, Any]], expected: bool,
) -> None:
    root, work = _vault(tmp_path, MODEL)
    _insert(work, summaries=summaries, runs=runs)
    assert _verdicts(root) == (expected, expected)


@pytest.mark.usefixtures("fake_backend")
def test_a_stored_prompt_version_is_counted_like_the_backend_speaks_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A conv-v2 backend: both commands count conv-v2 summaries, not the default."""

    monkeypatch.setattr(sys.modules[MODULE], "factory", lambda options=None: _TagBackend())
    root, work = _vault(tmp_path, MODEL)
    _insert(
        work,
        summaries=[(MODEL, "conv-v2")],
        runs=[{"backend_spec": SPEC, "prompt_version": "conv-v2"}],
    )
    assert _verdicts(root) == (False, False)
    # Without the stored version, the model's newest summary supplies it.
    root2, work2 = _vault(tmp_path / "second", MODEL)
    _insert(work2, summaries=[(MODEL, "conv-v2")], runs=[{"backend_spec": SPEC}])
    assert _verdicts(root2) == (False, False)


@pytest.mark.usefixtures("fake_backend")
def test_known_difference_without_any_run_of_the_spec(tmp_path: Path) -> None:
    """Documented: with no worker run recorded (only backfilled summaries) the overview
    cannot learn the model name without building the backend, so an ``expect_backend``
    naming the model reads as not in use there until the first worker run."""

    root, work = _vault(tmp_path, MODEL)
    _insert(work, summaries=[(MODEL, PROMPT_VERSION)], runs=[])
    assert _verdicts(root) == (False, True)
    root2, work2 = _vault(tmp_path / "spec", SPEC)
    _insert(work2, summaries=[(MODEL, PROMPT_VERSION)], runs=[])
    assert _verdicts(root2) == (False, False)


# --- r6 (audit I-1): runs the worker recorded with a refused backend ------------


def _refuse(monkeypatch: pytest.MonkeyPatch, cause: str) -> None:
    """Make the configured backend refused the way an operator would hit it."""

    module = sys.modules[MODULE]
    if cause == "no_key":

        def keyed(options: Any = None) -> _Backend:
            raise BackendUnavailable("no_key")

        monkeypatch.setattr(module, "factory", keyed)
    elif cause == "cloud_off":

        class _Cloud(_Backend):
            local = False

        monkeypatch.setattr(module, "factory", lambda options=None: _Cloud())
    else:  # not_importable: the adapter was uninstalled
        monkeypatch.delitem(sys.modules, MODULE)


@pytest.mark.usefixtures("fake_backend")
@pytest.mark.parametrize("cause", ["no_key", "cloud_off", "not_importable"])
@pytest.mark.parametrize("expect", [MODEL, SPEC])
def test_refused_worker_runs_count_for_the_configured_spec(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cause: str, expect: str
) -> None:
    """A real worker run with a refused backend is the spec's latest run: the overview
    reaches the ``conversations status`` verdict instead of reaching back to the last
    run that worked (audit r5 I-1)."""

    root, work = _vault(tmp_path, expect)
    _seed(work, earlier=True, latest="ok", summary=True)
    assert _verdicts(root) == (False, False)
    _refuse(monkeypatch, cause)
    runner = CliRunner()
    for _ in range(2):
        ran = runner.invoke(
            cli_app, ["conversations", "worker", "--root", str(root), "--no-ingest"]
        )
        assert "refused:" + SPEC in ran.output, ran.output
    refused_rows = 0
    with work.open() as connection:
        for row in connection.execute("SELECT status, report FROM runs"):
            if json.loads(row["report"]).get("backend") == "refused:" + SPEC:
                assert row["status"] == "degraded"
                refused_rows += 1
    assert refused_rows == 2
    # With the model name expected, both say not in use; with the spec expected,
    # ``conversations status`` still finds the spec among the names (unchanged).
    flagged = expect == MODEL
    assert _verdicts(root) == (flagged, flagged)
    full = runner.invoke(
        cli_app, ["status", "--full", "--json", *ROOMY_BUDGET, "--root", str(root)],
    )
    payload = json.loads(full.output)
    segment = payload["segments"]["conversations"]
    if flagged:
        assert segment["state"] == "degraded"
        assert segment["reasons"] == ["backend_not_in_use"]
        assert payload["overall"]["state"] != "ok"
        assert "conversations:backend_not_in_use" in payload["overall"]["reasons"]
        assert full.exit_code == 1
    else:
        assert "backend_not_in_use" not in segment["reasons"]

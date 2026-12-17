"""Static CI workflow check for agent-native adapter installation (M-A)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
CI_WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"


def _active_checks_lines(workflow: dict[str, Any]) -> list[tuple[int, int, str]]:
    """Return uncommented ``run`` lines as ``(step_idx, line_idx, line)`` for ``pytest``.

    The pytest shards install and probe memfw; ``checks`` is the job that gathers
    their results.
    """

    jobs = workflow["jobs"]
    assert "checks" in jobs
    assert "pytest" in jobs
    assert "standalone-wheels" in jobs
    active: list[tuple[int, int, str]] = []
    for step_idx, step in enumerate(jobs["pytest"]["steps"]):
        if not isinstance(step, dict) or "run" not in step:
            continue
        cond = step.get("if")
        if cond is False or (isinstance(cond, str) and cond.strip().lower() == "false"):
            continue
        for line_idx, raw_line in enumerate(str(step["run"]).splitlines()):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            assert "|| true" not in line and "|| :" not in line, line
            active.append((step_idx, line_idx, line))
    return active


def test_ci_checks_installs_and_probes_agent_native_before_pytest() -> None:
    """Verify each pytest shard installs agent-native with --no-deps and probes it first."""

    workflow = yaml.safe_load(CI_WORKFLOW.read_text(encoding="utf-8"))
    assert isinstance(workflow, dict)
    lines = _active_checks_lines(workflow)

    base_pos = next(
        ((s, ln) for s, ln, cmd in lines if "pip install -e '.[dev]'" in cmd),
        None,
    )
    adapter_install_pos = next(
        (
            (s, ln)
            for s, ln, cmd in lines
            if "pip install" in cmd
            and "--no-deps" in cmd
            and "./packages/adapters/memfw-adapter-agent-native" in cmd
        ),
        None,
    )
    probe_memfw_pos = next(
        ((s, ln) for s, ln, cmd in lines if "command -v memfw" in cmd),
        None,
    )
    probe_import_pos = next(
        (
            (s, ln)
            for s, ln, cmd in lines
            if " -I " in cmd and "import memfw_adapter_agent_native" in cmd
        ),
        None,
    )
    pytest_pos = next(
        ((s, ln) for s, ln, cmd in lines if "python .github/scripts/run-pytest.py" in cmd),
        None,
    )

    assert base_pos is not None, lines
    assert adapter_install_pos is not None, lines
    assert probe_memfw_pos is not None, lines
    assert probe_import_pos is not None, lines
    assert pytest_pos is not None, lines
    assert base_pos < adapter_install_pos < probe_memfw_pos <= probe_import_pos < pytest_pos
    assert probe_memfw_pos[0] == probe_import_pos[0]

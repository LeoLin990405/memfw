"""fix060: importing ``eval.stepG_runner`` must not touch proxy environment variables.

The loopback ``NO_PROXY`` / ``no_proxy`` entries belong to the runner's entry
point only. A fresh interpreter imports the module and reports what changed.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))
_LOOPBACK = "127.0.0.1,localhost,::1"
_START = {name: os.environ.get(name) for name in ("NO_PROXY", "no_proxy")}


def _clean_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if "proxy" not in k.lower()}
    env["PYTHONPATH"] = os.pathsep.join(
        [str(REPO_ROOT), str(REPO_ROOT / "src"), env.get("PYTHONPATH", "")]
    ).rstrip(os.pathsep)
    return env


def test_import_does_not_write_proxy_variables() -> None:
    code = (
        "import json,os;"
        "before=dict(os.environ);"
        "import eval.stepG_runner;"
        "after=dict(os.environ);"
        "print(json.dumps({k:[before.get(k),after.get(k)] for k in set(before)|set(after)"
        " if before.get(k)!=after.get(k)}))"
    )
    out = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        env=_clean_env(),
        capture_output=True,
        text=True,
        check=True,
        timeout=120,
    )
    changed = json.loads(out.stdout.strip().splitlines()[-1])
    assert changed == {}


def _unset_restoring(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    # setenv first so monkeypatch records the original state and undoes the
    # runner's write at teardown, even when the variable was absent.
    monkeypatch.setenv(name, "")
    monkeypatch.delenv(name)


def test_entry_point_helper_adds_loopback_once(monkeypatch: pytest.MonkeyPatch) -> None:
    import eval.stepG_runner as runner

    _unset_restoring(monkeypatch, "NO_PROXY")
    monkeypatch.setenv("no_proxy", "example.invalid")
    runner.ensure_loopback_no_proxy()
    assert os.environ["NO_PROXY"] == _LOOPBACK
    assert os.environ["no_proxy"] == f"example.invalid,{_LOOPBACK}"
    runner.ensure_loopback_no_proxy()
    assert os.environ["NO_PROXY"] == _LOOPBACK
    assert os.environ["no_proxy"] == f"example.invalid,{_LOOPBACK}"


def test_main_sets_loopback_before_dispatch(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import eval.stepG_runner as runner

    _unset_restoring(monkeypatch, "NO_PROXY")
    _unset_restoring(monkeypatch, "no_proxy")
    seen: dict[str, str | None] = {}

    def fake_load_config(_path: Path) -> dict[str, object]:
        seen["NO_PROXY"] = os.environ.get("NO_PROXY")
        seen["no_proxy"] = os.environ.get("no_proxy")
        return {}

    def fake_check(_config: dict[str, object]) -> dict[str, object]:
        return {}

    monkeypatch.setattr(runner, "load_config", fake_load_config)
    monkeypatch.setattr(runner, "check_endpoints", fake_check)
    assert runner.main(["--config", str(tmp_path / "unused.yaml"), "--stage", "check"]) == 0
    assert seen == {"NO_PROXY": _LOOPBACK, "no_proxy": _LOOPBACK}


def test_runner_model_traffic_sets_loopback_without_main(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sibling eval scripts reuse the runner's HTTP helpers without ``main``."""

    import eval.stepG_runner as runner

    _unset_restoring(monkeypatch, "NO_PROXY")
    _unset_restoring(monkeypatch, "no_proxy")
    seen: list[tuple[str | None, str | None]] = []

    class _Response:
        def __enter__(self) -> _Response:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

        def read(self) -> bytes:
            return b"{}"

    def fake_urlopen(_request: object, timeout: float = 0.0) -> _Response:
        del timeout
        seen.append((os.environ.get("NO_PROXY"), os.environ.get("no_proxy")))
        return _Response()

    monkeypatch.setattr(runner.urllib.request, "urlopen", fake_urlopen)
    assert runner._get_json("http://127.0.0.1:9/api/tags") == {}
    assert runner._post_json("http://127.0.0.1:9/api/chat", {}, timeout=1) == {}
    assert seen == [(_LOOPBACK, _LOOPBACK), (_LOOPBACK, _LOOPBACK)]


def test_zz_proxy_variables_restored_after_entry_point_tests() -> None:
    assert {name: os.environ.get(name) for name in _START} == _START

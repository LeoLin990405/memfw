"""R3 / I5 release gate: a documented install must replace an already-installed 0.1.2 wheel.

Same-version ``pip install`` leaves the old adapter on disk. The baseline wheel
is the adapter at the audit merge-base. The new wheel is whatever this tree
builds. The install command is the pip command in ``docs/conversations-share.md``.

Outside ``tests/`` so a default pytest run does not collect it. Run it on purpose:

``pytest release_gates/test_conv_trunc_r3_i5_upgrade.py``

The gate has run only when ``test_documented_upgrade_loads_the_new_adapter``
passed. A skip is not a pass. Missing ``uv`` or a missing build dependency
exits non-zero. Prepare these inputs first (also listed in
``docs/conversations-share.md``):

- History: commit ``f834ba61d3ad0433ce74e515925c73f261126f1f`` is in this clone
  (``git cat-file -t`` prints ``commit``). The gate builds the 0.1.2 wheel
  from that tree.
- Locked build dependency: ``hatchling==1.33.0``, from the adapter
  ``pyproject.toml`` ``[build-system]``, present in the uv cache. An empty
  cache fails the wheel build.
- pip seed: the gate runs ``uv venv --seed``. A venv without that seed has no
  pip, and ``python -m pip`` cannot install the wheel.
- Seed packages offline: the gate forces ``UV_OFFLINE=1``, and offline
  ``uv venv --seed`` (uv 0.13.3) does not read the seed from the uv cache. Set
  ``UV_FIND_LINKS`` to a local directory holding the ``pip``, ``setuptools``
  and ``wheel`` wheels; the gate passes it through.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
ADAPTER = ROOT / "packages" / "adapters" / "memfw-adapter-deepseek"
# Audit #2 merge-base. That adapter is 0.1.2 and rejects ``reasoning: disabled``.
BASELINE = "f834ba61d3ad0433ce74e515925c73f261126f1f"
_WHL = re.compile(r"dist/(memfw_adapter_deepseek-\d+\.\d+\.\d+-py3-none-any\.whl)")


def _version() -> str:
    data = tomllib.loads((ADAPTER / "pyproject.toml").read_text(encoding="utf-8"))
    return str(data["project"]["version"])


def _lock_version() -> str:
    text = (ROOT / "uv.lock").read_text(encoding="utf-8")
    marker = 'name = "memfw-adapter-deepseek"\nversion = "'
    start = text.index(marker) + len(marker)
    return text[start : text.index('"', start)]


def _documented_wheel() -> str:
    text = (ROOT / "docs" / "conversations-share.md").read_text(encoding="utf-8")
    found = _WHL.search(text)
    assert found is not None, "install example has no deepseek wheel filename"
    return found.group(1)


def _run(args: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> None:
    completed = subprocess.run(
        args,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr


def _offline_env() -> dict[str, str]:
    env = os.environ.copy()
    env["UV_OFFLINE"] = "1"
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        env.pop(name, None)
    return env


def _materialize_baseline(dest: Path) -> Path:
    dest.mkdir(parents=True)
    archive = subprocess.check_output(
        ["git", "-C", str(ROOT), "archive", BASELINE, "packages/adapters/memfw-adapter-deepseek"]
    )
    subprocess.run(["tar", "-x", "-C", str(dest)], input=archive, check=True)
    package = dest / "packages" / "adapters" / "memfw-adapter-deepseek"
    for name in ("LICENSE", "NOTICE"):
        target = package / name
        if target.is_symlink() or not target.is_file():
            target.unlink(missing_ok=True)
            shutil.copyfile(ROOT / name, target)
    project = (package / "pyproject.toml").read_text(encoding="utf-8")
    project = project.replace("[tool.uv.sources]\nmemfw-ports = { workspace = true }\n\n", "")
    (package / "pyproject.toml").write_text(project, encoding="utf-8")
    return package


def _python_check(python: Path, code: str) -> str:
    completed = subprocess.run(
        [str(python), "-I", "-c", code],
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    return completed.stdout


def test_documented_upgrade_loads_the_new_adapter(tmp_path: Path) -> None:
    if shutil.which("uv") is None:
        pytest.fail("release gate prerequisite missing: uv is not on PATH")
    if (
        subprocess.run(
            ["git", "-C", str(ROOT), "cat-file", "-t", BASELINE],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
        != "commit"
    ):
        pytest.fail(f"release gate prerequisite missing: git object {BASELINE}")
    version = _version()
    assert version == _lock_version()
    wheel_name = _documented_wheel()
    assert wheel_name == f"memfw_adapter_deepseek-{version}-py3-none-any.whl"
    assert version != "0.1.2"

    env = _offline_env()
    baseline_pkg = _materialize_baseline(tmp_path / "baseline-src")
    baseline_dist = tmp_path / "baseline-dist"
    _run(["uv", "build", "--wheel", "--out-dir", str(baseline_dist)], cwd=baseline_pkg, env=env)
    (baseline_wheel,) = baseline_dist.glob("memfw_adapter_deepseek-0.1.2-*.whl")

    dist = tmp_path / "dist"
    _run(
        ["uv", "build", "--wheel", "--package", "memfw-adapter-deepseek", "-o", str(dist)],
        cwd=ROOT,
        env=env,
    )
    _run(
        ["uv", "build", "--wheel", "--package", "memfw-ports", "-o", str(dist)],
        cwd=ROOT,
        env=env,
    )
    new_wheel = dist / wheel_name
    assert new_wheel.is_file(), sorted(path.name for path in dist.glob("*.whl"))
    (ports_wheel,) = dist.glob("memfw_ports-*.whl")

    venv = tmp_path / "venv"
    _run(
        [
            "uv",
            "venv",
            "--quiet",
            "--seed",
            "--python",
            f"{sys.version_info[0]}.{sys.version_info[1]}",
            str(venv),
        ],
        env=env,
    )
    python = venv / "bin" / "python"
    pip = [str(python), "-m", "pip", "install", "--no-deps"]
    _run([*pip, str(ports_wheel), str(baseline_wheel)], env=env)
    before = _python_check(
        python,
        "import memfw_adapter_deepseek as m\n"
        "from memfw_adapter_deepseek import Settings\n"
        "from memfw_ports.models import BackendUnavailable\n"
        "assert m.__version__ == '0.1.2'\n"
        "try:\n"
        "    Settings.from_options({'reasoning': 'disabled', 'max_output_tokens': 1024})\n"
        "except BackendUnavailable as exc:\n"
        "    assert exc.code == 'bad_option'\n"
        "else:\n"
        "    raise SystemExit('baseline accepted the recommended config')\n",
    )
    assert before == ""

    # The published command. No --force-reinstall and no --upgrade flag.
    _run([*pip, str(new_wheel)], env=env)
    _python_check(
        python,
        "import memfw_adapter_deepseek as m\n"
        "from memfw_adapter_deepseek import DeepSeekBackend, Settings\n"
        f"assert m.__version__ == {version!r}\n"
        "settings = Settings.from_options({\n"
        "    'model': 'deepseek-flash',\n"
        "    'reasoning': 'disabled',\n"
        "    'max_output_tokens': 1024,\n"
        "})\n"
        "backend = DeepSeekBackend(settings, key='unit-test-key-0000-not-real')\n"
        "assert backend.max_output_tokens == 1024\n"
        "body = backend.request_body('chunk_summary', {'turns': []}, max_tokens=1024)\n"
        "assert body['max_tokens'] == 1024\n"
        "assert body['thinking'] == {'type': 'disabled'}\n"
        "assert body['model'] == 'deepseek-flash'\n",
    )

"""Round-3 acceptance tests for ``fix-conv-summary-truncation`` (target 0.8.2).

The planning addendum (2026-12-05, Codex audit #2 items I5/I6/M3) added three
requirements:

- I5: the standalone ``memfw-adapter-deepseek`` distribution must bump its
  version with every behaviour change, and installing it the way the release
  documentation says (plain ``pip install --no-deps`` of the wheel, no
  ``--force-reinstall`` / ``--upgrade``) must actually replace an installed
  older wheel;
- I6: an HTTP 200 whose ``usage`` is missing or not a finite non-negative
  integer token count is charged the reservation made before the request
  (never 0, never skipped), and the summary is still written;
- M3: a rate that is an integer beyond float range (``10**400``) is
  ``bad_option`` at load, not an uncaught exception.

Everything here is black box and offline: wheels are built in-process with
the standard library from ``git archive`` output, the only pip installs are
local ``--no-deps`` wheel paths with ``PIP_NO_INDEX=1``, and the only sockets
are the loopback stand-in the shared support module already guards.  The
synthetic ``DEEPSEEK_API_KEY`` is not a credential.

While the change was undelivered the new tests carried
``xfail(strict=True, reason="fixed by conv-trunc r3")``; on the baseline
``fe5ac70a`` every node went red (xfailed), on the delivery tip they turned
into strict XPASS, and the markers were then removed, so the committed file
runs plain: the delivery tip passes all seven nodes and the baseline fails
them (see EXPECTED.md).
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import re
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from pathlib import Path
from typing import Any

import conv_truncation_support as support
import pytest

#: The repository root the suite is checked out in (the runner copies the
#: suite into a throwaway worktree, so the docs live three levels up from
#: this file in every run).
REPO_ROOT = Path(__file__).resolve().parents[3]

#: Adapter package location inside the repository tree.
ADAPTER_PKG = "packages/adapters/memfw-adapter-deepseek"

#: The port-contract package the adapter depends on (memfw-ports==0.4.0); its
#: sources also live outside its own directory (``src/memfw/ports``), so
#: both paths are archived together.
PORTS_PKG = "packages/memfw-ports"

#: The baseline commit the previous released adapter wheel is built from
#: (named by the planning card).
OLD_ADAPTER_REF = "f834ba61"

#: The release document whose install command the scenario points at.
RELEASE_DOC = "docs/conversations-share.md"


def _offline_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """The environment for every subprocess: no proxies, no package index."""
    env = {k: v for k, v in os.environ.items() if k not in support.PROXY_VARIABLES}
    env["PIP_NO_INDEX"] = "1"
    env["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    env["UV_OFFLINE"] = "1"
    if extra:
        env.update(extra)
    return env


def _checked_run(
    args: list[str], *, cwd: Path, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a command that must succeed, failing loudly with its stderr."""
    proc = subprocess.run(
        args,
        cwd=cwd,
        env=_offline_env(extra_env),
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, (
        f"command failed rc={proc.returncode}: {' '.join(args)}\n{proc.stderr[-2000:]}"
    )
    return proc


def _git_archive(ref: str, paths: list[str], dest: Path) -> None:
    """Extract ``paths`` of ``ref`` into ``dest`` without touching anything else."""
    dest.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        ["git", "archive", "--format=tar", ref, "--", *paths],
        cwd=REPO_ROOT,
        env=_offline_env(),
        capture_output=True,
        timeout=120,
    )
    assert proc.returncode == 0, f"git archive {ref} failed: {proc.stderr.decode()[-2000:]}"
    with tarfile.open(fileobj=io.BytesIO(proc.stdout), mode="r:") as tar:
        tar.extractall(dest, filter="data")


def _wheel_files(
    pyproject: dict[str, Any], pkg_dir: Path, name: str
) -> list[tuple[str, bytes]]:
    """The (arcname, data) pairs a wheel for ``pkg_dir`` must contain.

    Mirrors the two ``[tool.hatch.build.targets.wheel]`` shapes the packages
    in this repository use: a ``packages`` list (plain ``src/<pkg>`` layout)
    and ``force-include`` mappings for files living outside the package
    directory (the ports package).  Only ``pyproject.toml`` build metadata is
    read; no implementation file is inspected.
    """
    wheel_cfg = (
        pyproject.get("tool", {})
        .get("hatch", {})
        .get("build", {})
        .get("targets", {})
        .get("wheel", {})
    )
    packages = wheel_cfg.get("packages") or [f"src/{name.replace('-', '_')}"]
    entries: list[tuple[str, bytes]] = []
    for pkg in packages:
        src = (pkg_dir / pkg).resolve()
        for path in sorted(p for p in src.rglob("*") if p.is_file()):
            if path.suffix == ".pyc" or "__pycache__" in path.parts:
                continue
            arc = f"{src.name}/{path.relative_to(src).as_posix()}"
            entries.append((arc, path.read_bytes()))
    for source, dest in wheel_cfg.get("force-include", {}).items():
        src = (pkg_dir / source).resolve()
        if src.is_dir():
            for path in sorted(p for p in src.rglob("*") if p.is_file()):
                if path.suffix == ".pyc" or "__pycache__" in path.parts:
                    continue
                entries.append((f"{dest}/{path.relative_to(src).as_posix()}", path.read_bytes()))
        else:
            entries.append((dest, src.read_bytes()))
    return entries


def _build_wheel(tree: Path, pkg_rel: str, out_dir: Path) -> Path:
    """Build a pure-python wheel for ``pkg_rel`` inside ``tree``, offline."""
    pkg_dir = (tree / pkg_rel).resolve()
    pyproject = tomllib.loads((pkg_dir / "pyproject.toml").read_text())
    project = pyproject["project"]
    name: str = project["name"]
    version: str = project["version"]
    module = name.replace("-", "_")
    dist_info = f"{module}-{version}.dist-info"
    wheel_name = f"{module}-{version}-py3-none-any.whl"

    metadata = ["Metadata-Version: 2.1", f"Name: {name}", f"Version: {version}"]
    if project.get("requires-python"):
        metadata.append(f"Requires-Python: {project['requires-python']}")
    metadata += [f"Requires-Dist: {dep}" for dep in project.get("dependencies", [])]

    entries = _wheel_files(pyproject, pkg_dir, name)
    entries.append((f"{dist_info}/METADATA", ("\n".join(metadata) + "\n\n").encode()))
    entries.append(
        (
            f"{dist_info}/WHEEL",
            b"Wheel-Version: 1.0\n"
            b"Generator: conv-truncation-acceptance-tests\n"
            b"Root-Is-Purelib: true\n"
            b"Tag: py3-none-any\n",
        )
    )
    record_lines = []
    for arc, data in entries:
        digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode()
        record_lines.append(f"{arc},sha256={digest},{len(data)}")
    record_lines.append(f"{dist_info}/RECORD,,")
    entries.append((f"{dist_info}/RECORD", ("\n".join(record_lines) + "\n").encode()))

    out_dir.mkdir(parents=True, exist_ok=True)
    wheel = out_dir / wheel_name
    with zipfile.ZipFile(wheel, "w", zipfile.ZIP_DEFLATED) as archive:
        for arc, data in entries:
            archive.writestr(arc, data)
    return wheel


def _release_install_wheel_name(doc: str) -> str:
    """The ``dist/<name>.whl`` the release doc tells operators to install.

    The requirement pins the documented command shape: plain
    ``python -m pip install --no-deps`` of a built wheel, without
    ``--force-reinstall`` or ``--upgrade``.  A document that lacks such a
    command is a spec gap and fails here, loudly, instead of the test
    inventing one.
    """
    for line in doc.splitlines():
        if "-m pip install" not in line or ".whl" not in line:
            continue
        match = re.search(r"dist/([A-Za-z0-9_.-]+\.whl)", line)
        if not match:
            continue
        if "--force-reinstall" in line or "--upgrade" in line:
            pytest.fail(f"release doc adds --force-reinstall/--upgrade: {line.strip()}")
        if "--no-deps" not in line:
            pytest.fail(f"release doc install command lacks --no-deps: {line.strip()}")
        return match.group(1)
    pytest.fail(
        f"spec gap: {RELEASE_DOC} has no 'pip install --no-deps dist/<wheel>' command"
    )


#: The probe every ``python -I`` subprocess runs: it reports the installed
#: version, where the module was loaded from, and how the recommended
#: deployment config (reasoning: disabled, max_output_tokens: 1024) fares.
_PROBE_SCRIPT = """\
import importlib.metadata as metadata
import json

import memfw_adapter_deepseek as adapter

out = {"version": metadata.version("memfw-adapter-deepseek"), "file": adapter.__file__}
try:
    backend = adapter.factory(
        {"base_url": "http://127.0.0.1:1", "reasoning": "disabled", "max_output_tokens": 1024}
    )
    out["result"] = "accepted"
    out["declared_cap"] = getattr(backend, "max_output_tokens", None)
except Exception as exc:  # noqa: BLE001 -- the failure surface is the subject
    out["result"] = "refused"
    out["code"] = str(getattr(exc, "code", ""))
    out["type"] = type(exc).__name__
print(json.dumps(out))
"""


def _venv_probe(venv_python: Path, cwd: Path) -> dict[str, Any]:
    """Run the probe with ``python -I`` inside the fresh venv."""
    proc = subprocess.run(
        [str(venv_python), "-I", "-"],
        input=_PROBE_SCRIPT,
        cwd=cwd,
        env=_offline_env({"DEEPSEEK_API_KEY": support.SYNTHETIC_KEY}),
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert proc.returncode == 0, f"probe failed: {proc.stderr[-2000:]}"
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _version_key(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def test_adapter_wheel_upgrade_from_the_previous_release(tmp_path: Path) -> None:
    """Requirement: 独立适配器升级必须生效.

    Scenario: 从旧 wheel 按文档升级.

    A clean virtualenv first gets the previous adapter wheel (built offline
    from ``git archive f834ba61``), on which the recommended deployment
    config (``reasoning: disabled`` + ``max_output_tokens: 1024``) is
    ``bad_option``.  Installing the wheel of the commit under test with the
    release document's own command (plain ``pip install --no-deps``, no
    ``--force-reinstall``/``--upgrade``) must then make ``python -I`` read a
    strictly higher version and accept the recommended config.  The probe
    also pins the loaded module inside the venv, so a wheel that does not
    replace the old install cannot pass.
    """
    wheels = tmp_path / "wheels"
    tree_old = tmp_path / "tree-old"
    tree_head = tmp_path / "tree-head"
    _git_archive(OLD_ADAPTER_REF, [ADAPTER_PKG, PORTS_PKG, "src/memfw/ports"], tree_old)
    _git_archive("HEAD", [ADAPTER_PKG, PORTS_PKG, "src/memfw/ports"], tree_head)

    # Separate output dirs: on the baseline both builds carry the same
    # version and therefore the same wheel filename, and sharing one dir
    # would silently overwrite the old wheel with the new one.
    wheels_old = wheels / "old"
    wheels_new = wheels / "new"
    ports_wheel = _build_wheel(tree_head, PORTS_PKG, wheels)
    old_wheel = _build_wheel(tree_old, ADAPTER_PKG, wheels_old)
    new_wheel = _build_wheel(tree_head, ADAPTER_PKG, wheels_new)

    venv = tmp_path / "venv"
    _checked_run([sys.executable, "-m", "venv", str(venv)], cwd=tmp_path)
    venv_python = venv / "bin" / "python"

    # The release doc says to install the ports wheel next to the adapter.
    _checked_run(
        [str(venv_python), "-m", "pip", "install", "--no-deps", str(ports_wheel)],
        cwd=tmp_path,
    )
    _checked_run(
        [str(venv_python), "-m", "pip", "install", "--no-deps", str(old_wheel)],
        cwd=tmp_path,
    )

    old_state = _venv_probe(venv_python, tmp_path)
    assert old_state["result"] == "refused", old_state
    assert old_state["code"] == "bad_option", old_state
    old_version = old_state["version"]

    doc_wheel = _release_install_wheel_name((REPO_ROOT / RELEASE_DOC).read_text())
    assert doc_wheel == new_wheel.name, (
        f"release doc names {doc_wheel}, the ref under test builds {new_wheel.name}"
    )

    # The release document's command, with its <memfw venv> placeholder filled
    # by the venv being upgraded.  Deliberately no --force-reinstall/--upgrade.
    _checked_run(
        [str(venv_python), "-m", "pip", "install", "--no-deps", str(new_wheel)],
        cwd=tmp_path,
    )

    new_state = _venv_probe(venv_python, tmp_path)
    assert new_state["result"] == "accepted", new_state
    assert new_state["declared_cap"] == 1024, new_state
    assert _version_key(new_state["version"]) > _version_key(old_version), (
        old_version,
        new_state["version"],
    )
    assert Path(new_state["file"]).is_relative_to(venv), new_state


def _load_failure_surface(
    setup: support.WorkerSetup, conversations: dict[str, object]
) -> str:
    """Run one worker pass and return the public text a load failure surfaces in."""
    try:
        report = support.run_worker(setup, conversations=conversations)
    except Exception as exc:  # noqa: BLE001 -- the public surface may raise
        surface = f"{type(exc).__name__}: {exc} code={getattr(exc, 'code', '')}"
    else:
        surface = json.dumps(report.__dict__, default=str)
    return surface.lower()


def _conservative_charge_setup(
    fake_endpoint: support.FakeEndpoint,
    worker_setup: support.WorkerSetup,
    monkeypatch: pytest.MonkeyPatch,
    usage: object,
) -> Any:
    """One worker pass against a 200 reply whose ``usage`` is ``usage``.

    ``max_run_cost_usd`` is 1.5x the output reservation (1024 * 0.42 USD per
    million tokens, with the input rate zero): enough for the first
    reservation, not for a second.  1.5x instead of exactly 1x keeps the
    comparison clear of float rounding across arithmetic orders while still
    failing any charge below half the reservation (the second attempt fits
    exactly when the charge is <= 0.5x).
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    fake_endpoint.usage = usage
    reservation = 1024 * 0.42 / 1_000_000
    return support.run_worker(
        worker_setup,
        conversations=support.deepseek_conversations(
            fake_endpoint.url,
            max_output_tokens=1024,
            price_in_per_mtok=0,
            price_out_per_mtok=0.42,
            max_run_cost_usd=1.5 * reservation,
        ),
    )


@pytest.mark.parametrize(
    "usage",
    [
        support.OMIT_USAGE,
        "prompt_tokens: 10",
        {"prompt_tokens": -3, "completion_tokens": 5, "total_tokens": 2},
        {"prompt_tokens": float("nan"), "completion_tokens": 5, "total_tokens": float("nan")},
    ],
    ids=["absent", "string", "negative", "nan"],
)
def test_unreadable_usage_is_charged_the_reservation(
    usage: object,
    fake_endpoint: support.FakeEndpoint,
    worker_setup: support.WorkerSetup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement: 成功回包读不出用量时保守入账.

    Scenario: usage 缺失 (plus the string / negative / NaN token variants
    the requirement names).

    A 200 reply with a usable body but a ``usage`` that is missing, not an
    object, or not finite non-negative integer token counts is charged the
    reservation made before the request -- never 0, never skipped.  The
    chunk summary is written, and with a budget that only fits one
    reservation the second request must never be sent (the run stops with
    ``backend_budget``).  The run's token ledger must carry at least the
    1024-token output reservation.
    """
    report = _conservative_charge_setup(fake_endpoint, worker_setup, monkeypatch, usage)

    assert report.status == "ok", report
    assert report.errors == {}, report
    assert report.stopped == "backend_budget", report
    assert report.tokens >= 1024, report
    assert len(fake_endpoint.requests) == 1, fake_endpoint.requests

    summaries = support.summary_rows(worker_setup)
    assert len(summaries) == 1, summaries
    assert summaries[0]["chunk_start"] == 0, summaries

    chunk = support.job_rows(worker_setup, kind="chunk_summary")
    assert len(chunk) == 1 and chunk[0]["status"] == "done", chunk
    session = support.job_rows(worker_setup, kind="session_summary")
    assert len(session) == 1, session
    assert session[0]["status"] == "pending" and session[0]["attempts"] == 0, session


@pytest.mark.parametrize(
    "field", ["price_in_per_mtok", "price_out_per_mtok"], ids=["in", "out"]
)
def test_huge_integer_rate_is_bad_option_and_sends_nothing(
    field: str,
    fake_endpoint: support.FakeEndpoint,
    worker_setup: support.WorkerSetup,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Requirement: 超大整数费率.

    Scenario: a rate of ``10**400`` (an integer beyond float range).

    Loading must fail publicly as ``bad_option`` without raising an uncaught
    exception, and no request may be sent.
    """
    monkeypatch.setenv("DEEPSEEK_API_KEY", support.SYNTHETIC_KEY)
    conversations = support.deepseek_conversations(fake_endpoint.url, **{field: 10**400})

    surface = _load_failure_surface(worker_setup, conversations)
    assert "unavailable:bad_option" in surface, surface
    assert fake_endpoint.requests == []

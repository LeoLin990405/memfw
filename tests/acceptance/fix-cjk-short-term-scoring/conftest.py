# ruff: noqa: E501
"""Fixtures for the fix-cjk-short-term-scoring acceptance suite.

Normative documents: `specs/notes-fts-cjk-ranking/spec.md`, `design.md`
(开发交付后裁定 / 同源审计 #1 裁定 / r2 交付裁定) and
`docs/cjk-short-term-scoring.md` -- only their scenarios and named surfaces are
used.  The implementation is never read.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import _cjk_env as cjk_env  # noqa: E402
import _cjk_vault as cjk_vault  # noqa: E402


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No product variable, no proxy, and an isolated HOME/XDG per test."""
    for name in list(os.environ):
        if name in cjk_env.PROXY_VARS:
            monkeypatch.delenv(name, raising=False)
        elif name.startswith("MEMFW_") and name not in cjk_env.KEEP_VARS:
            monkeypatch.delenv(name, raising=False)
    for key, value in cjk_env.fake_home(tmp_path).items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")


@pytest.fixture(scope="session")
def vault_templates(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """Build every fixed vault once, with an isolated HOME of its own."""
    root = tmp_path_factory.mktemp("cjk-templates")
    env = cjk_env.child_env(cjk_env.fake_home(root))
    cjk_vault.assert_spec_vault_shape()
    cjk_vault.assert_formula_fixture_shapes()
    cjk_vault.assert_cap_fixture_shape()
    templates = {
        "spec": cjk_vault.build_vault(root / "spec", list(cjk_vault.SPEC_MEMORIES), env=env),
        "golden": cjk_vault.build_vault(root / "golden", list(cjk_vault.GOLDEN_MEMORIES), env=env),
        "admission_visible": cjk_vault.build_vault(
            root / "admission-visible",
            cjk_vault.admission_memories(with_private=False),
            env=env,
        ),
        "admission_private": cjk_vault.build_vault(
            root / "admission-private",
            cjk_vault.admission_memories(with_private=True),
            env=env,
        ),
        "tie": cjk_vault.build_vault(root / "tie", list(cjk_vault.TIE_MEMORIES), env=env),
        "tie-control": cjk_vault.build_vault(
            root / "tie-control", list(cjk_vault.TIE_CONTROL_MEMORIES), env=env
        ),
        "k1": cjk_vault.build_vault(root / "k1", list(cjk_vault.K1_MEMORIES), env=env),
        "b": cjk_vault.build_vault(root / "b", list(cjk_vault.B_MEMORIES), env=env),
        "overlap": cjk_vault.build_vault(
            root / "overlap", list(cjk_vault.OVERLAP_MEMORIES), env=env
        ),
        "stats_visible": cjk_vault.build_vault(
            root / "stats-visible", cjk_vault.stats_memories(with_private=False), env=env
        ),
        "stats_private": cjk_vault.build_vault(
            root / "stats-private", cjk_vault.stats_memories(with_private=True), env=env
        ),
        "boundary": cjk_vault.build_vault(
            root / "boundary", list(cjk_vault.BOUNDARY_MEMORIES), env=env
        ),
    }
    return templates


def _copy(templates: dict[str, Path], name: str, tmp_path: Path) -> Path:
    return cjk_vault.copy_vault(templates[name], tmp_path / name)


@pytest.fixture
def spec_vault(vault_templates: dict[str, Path], tmp_path: Path) -> Path:
    """The spec scenario vault: A (3x 迁移 + 1x 备份), B (scheduler), 6 fillers."""
    return _copy(vault_templates, "spec", tmp_path)


@pytest.fixture
def golden_vault(vault_templates: dict[str, Path], tmp_path: Path) -> Path:
    """The rich vault used by the golden matrix and the non-CJK tests."""
    return _copy(vault_templates, "golden", tmp_path)


@pytest.fixture
def admission_vaults(vault_templates: dict[str, Path], tmp_path: Path) -> tuple[Path, Path]:
    """`(visible only, visible + one local-private memory)`."""
    return (
        _copy(vault_templates, "admission_visible", tmp_path),
        _copy(vault_templates, "admission_private", tmp_path),
    )


@pytest.fixture
def tie_vault(vault_templates: dict[str, Path], tmp_path: Path) -> Path:
    """Two memories with byte-identical title and body (scores tie)."""
    return _copy(vault_templates, "tie", tmp_path)


@pytest.fixture
def tie_control_vault(vault_templates: dict[str, Path], tmp_path: Path) -> Path:
    """The control: the later path is the better scoring document."""
    return _copy(vault_templates, "tie-control", tmp_path)


@pytest.fixture
def k1_vault(vault_templates: dict[str, Path], tmp_path: Path) -> Path:
    """The k1 fixture vault (the order depends on the saturation constant)."""
    return _copy(vault_templates, "k1", tmp_path)


@pytest.fixture
def b_vault(vault_templates: dict[str, Path], tmp_path: Path) -> Path:
    """The b fixture vault (the order depends on the length normalisation)."""
    return _copy(vault_templates, "b", tmp_path)


@pytest.fixture
def overlap_vault(vault_templates: dict[str, Path], tmp_path: Path) -> Path:
    """The tf fixture vault (ababab holds one non-overlapping abab)."""
    return _copy(vault_templates, "overlap", tmp_path)


@pytest.fixture
def stats_vaults(vault_templates: dict[str, Path], tmp_path: Path) -> tuple[Path, Path]:
    """(visible only, visible + one local-private memory) for the
    statistics-scope fixture."""
    return (
        _copy(vault_templates, "stats_visible", tmp_path),
        _copy(vault_templates, "stats_private", tmp_path),
    )


@pytest.fixture
def boundary_vault(vault_templates: dict[str, Path], tmp_path: Path) -> Path:
    """Two memories whose order flips if tf counts across the content/title boundary."""
    return _copy(vault_templates, "boundary", tmp_path)


@pytest.fixture
def cap_vault_factory(tmp_path: Path):
    """Build a vault with an exact number of notes-index sections."""

    def factory(n_memories: int, sections_each: int, *, extra_sections: int = 0) -> Path:
        root = tmp_path / f"cap-{n_memories}x{sections_each}+{extra_sections}"
        env = cjk_env.child_env(cjk_env.fake_home(tmp_path))
        return cjk_vault.build_vault(
            root,
            cjk_vault.cap_memories(n_memories, sections_each, extra_sections=extra_sections),
            env=env,
        )

    return factory


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """Apply the baseline strict-xfail marks when explicitly asked to.

    Inert unless `MEMFW_BASELINE_XFAIL=1`; see `_cjk_baseline.py`.

    A listed test whose *module* was not collected at all (for example because
    the run passes `--ignore=.../test_latency_gate.py`, which the load-sensitive
    latency gate needs on a busy machine) is skipped instead of failing the run:
    excluding a module is the caller's decision, not list rot.  A listed test
    whose module *was* collected but whose id is gone is still a hard error, so
    the list cannot rot silently.
    """
    if os.environ.get("MEMFW_BASELINE_XFAIL") != "1":
        return
    import _cjk_baseline

    collected = {
        f"{Path(str(item.fspath)).name}::{item.nodeid.split('::', 1)[1]}" for item in items
    }
    modules = {key.split("::", 1)[0] for key in collected}
    marked = 0
    for item in items:
        key = f"{Path(str(item.fspath)).name}::{item.nodeid.split('::', 1)[1]}"
        if key in _cjk_baseline.BASELINE_RED:
            # `reason` must be a string: pytest's junit plugin calls
            # `removeprefix` on it, and a 1-tuple (a generated list with a
            # trailing comma) crashed the whole run with an INTERNALERROR.
            item.add_marker(
                pytest.mark.xfail(strict=True, reason=str(_cjk_baseline.REASON))
            )
            marked += 1

    missing = sorted(_cjk_baseline.BASELINE_RED - collected)
    stale = [key for key in missing if key.split("::", 1)[0] in modules]
    if stale:
        raise pytest.UsageError(
            f"基线必红清单里有 {len(stale)} 条在本次收集中不存在: {stale[:10]}"
        )
    uncollected = sorted({key.split("::", 1)[0] for key in missing if key not in stale})
    if uncollected:
        print(
            f"[baseline-xfail] 已标记 {marked} 条；这些模块本次未收集，清单里的对应条目跳过: "
            f"{uncollected}"
        )

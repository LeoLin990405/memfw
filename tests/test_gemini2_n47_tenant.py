"""070-N47: a confirmed note-meta sidecar requires canonical tenant ``""``.

catalog-store-v1 §5 (Leo 2026-11-25, 070-N47): ``tenant`` is required in a
confirmed sidecar and uses the vault's canonical tenant value ``""``.
``default`` is not an alias of ``""`` and is a tenant mismatch. Absent, null,
empty-scalar, whitespace-only, non-string, control-character, and non-``""``
tenant values fail closed with ``invalid_note_sidecar`` without modifying any
existing catalogue. Synthetic data only.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
from dataclasses import dataclass
from pathlib import Path

import pytest
from memfw_catalog import builder as builder_module
from memfw_catalog.builder import CatalogBuilder, CatalogError

NOTE_PATH = "alpha.md"
NOTE_REF = "kh:alpha.md"
CONCEPT_REF = "concept:tool:example"
SIDECAR_BODY_SENTINEL = "N47_SIDECAR_BODY_SENTINEL"


@dataclass(frozen=True, slots=True)
class _VaultState:
    name: str
    memory_id: str | None
    memory_lines: tuple[str, ...]
    expected_kind: str | None
    expected_tenant: str | None


VAULT_STATES: tuple[_VaultState, ...] = (
    _VaultState(
        name="no-memories",
        memory_id=None,
        memory_lines=(),
        expected_kind=None,
        expected_tenant=None,
    ),
    _VaultState(
        name="mem-empty",
        memory_id="mem-001",
        memory_lines=('tenant: ""',),
        expected_kind="memory",
        expected_tenant="",
    ),
    _VaultState(
        name="mem-omitted",
        memory_id="mem-001",
        memory_lines=(),
        expected_kind="memory",
        expected_tenant="",
    ),
    _VaultState(
        name="mem-tenant-a",
        memory_id="mem-001",
        memory_lines=("tenant: tenant-a",),
        expected_kind="memory",
        expected_tenant="tenant-a",
    ),
    _VaultState(
        name="mem-default",
        memory_id="mem-001",
        memory_lines=("tenant: default",),
        expected_kind="memory",
        expected_tenant="default",
    ),
    _VaultState(
        name="event-default",
        memory_id="evt-001",
        memory_lines=(
            "tenant: default",
            "tags: [fleet_path:feedback-change-event-synthetic]",
        ),
        expected_kind="event",
        expected_tenant="default",
    ),
)

_STATE_BY_NAME: dict[str, _VaultState] = {state.name: state for state in VAULT_STATES}


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    xdg_defaults = {
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
    }
    for name in list(os.environ):
        if name.startswith(("XDG_", "MEMFW_", "FLEET_MEMORY_")) and name not in xdg_defaults:
            monkeypatch.delenv(name, raising=False)
    for name, value in xdg_defaults.items():
        monkeypatch.setenv(name, value)


@pytest.fixture(params=["pyyaml", "fallback"])
def parser(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    if request.param == "fallback":
        monkeypatch.setattr(builder_module, "_yaml", None)
    elif builder_module._yaml is None:
        pytest.skip("PyYAML not installed")
    return str(request.param)


def _write_memory(root: Path, memory_id: str, extra_lines: tuple[str, ...]) -> None:
    memories = root / "memories"
    memories.mkdir(parents=True, exist_ok=True)
    lines = [
        "---",
        f"id: {memory_id}",
        "type: memory",
        *extra_lines,
        "privacy: public",
        "status: confirmed",
        "lifecycle: active",
        "tier: hot",
        "is_stub: false",
        "layer: current",
        "---",
        "",
        "synthetic memory body",
        "",
    ]
    (memories / f"{memory_id}.md").write_text("\n".join(lines), encoding="utf-8")


def _write_sidecar(root: Path, tenant_line: str | None) -> None:
    digest = hashlib.sha256(NOTE_PATH.encode("utf-8")).hexdigest()
    sidecar = root / "note-meta" / f"{digest}.md"
    sidecar.parent.mkdir(parents=True, exist_ok=True)
    lines = ["---", f"path: {NOTE_PATH}"]
    if tenant_line is not None:
        lines.append(tenant_line)
    lines += [
        "privacy: shared",
        "about:",
        f"  - {CONCEPT_REF}",
        "---",
        SIDECAR_BODY_SENTINEL,
        "",
    ]
    sidecar.write_text("\n".join(lines), encoding="utf-8")


def _write_vault(root: Path, state: _VaultState, tenant_line: str | None) -> None:
    concept = root / "concepts" / "Tool" / "example.md"
    concept.parent.mkdir(parents=True, exist_ok=True)
    concept.write_text(
        "---\noid: concept:tool:example\nclass: Tool\npref_label: Example\nstatus: active\n---\n",
        encoding="utf-8",
    )
    notes = root / "notes"
    notes.mkdir(parents=True, exist_ok=True)
    (notes / NOTE_PATH).write_text("# Synthetic note\n\nsynthetic body\n", encoding="utf-8")
    if state.memory_id is not None:
        _write_memory(root, state.memory_id, state.memory_lines)
    else:
        (root / "memories").mkdir(parents=True, exist_ok=True)
    _write_sidecar(root, tenant_line)


def _assert_no_sentinel_in_db(database: Path, sentinel: str) -> None:
    with sqlite3.connect(database) as connection:
        tables = [
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        ]
        assert "objects" in tables
        for table in tables:
            quoted = '"' + table.replace('"', '""') + '"'
            for row in connection.execute(f"SELECT * FROM {quoted}").fetchall():
                for cell in row:
                    if cell is not None:
                        assert sentinel not in str(cell)


VAULT_STATE_PARAMS = [pytest.param(state, id=state.name) for state in VAULT_STATES]

POSITIVE_SIDECARS = [
    pytest.param('tenant: ""', id="double-quoted-empty"),
    pytest.param("tenant: ''", id="single-quoted-empty"),
]

NEGATIVE_SIDECARS = [
    pytest.param("tenant: default", id="default-unquoted"),
    pytest.param('tenant: "default"', id="default-quoted"),
    pytest.param("tenant: Default", id="default-titlecase"),
    pytest.param("tenant: tenant-a", id="tenant-a"),
    pytest.param("tenant: other", id="other"),
    pytest.param(None, id="omitted-key"),
    pytest.param("tenant: null", id="null"),
    pytest.param("tenant: ~", id="tilde-null"),
    pytest.param("tenant:", id="bare-empty"),
    pytest.param('tenant: "   "', id="spaces-only"),
    pytest.param('tenant: "\\t"', id="tab-only"),
    pytest.param("tenant: 0", id="int-zero"),
    pytest.param("tenant: false", id="bool-false"),
    pytest.param("tenant: []", id="empty-list"),
    pytest.param('tenant: "a\\nb"', id="newline-control"),
]

REBUILD_VAULT_STATES = [
    pytest.param(_STATE_BY_NAME["mem-default"], id="mem-default"),
    pytest.param(_STATE_BY_NAME["no-memories"], id="no-memories"),
]

REBUILD_NEGATIVE_SIDECARS = [
    pytest.param("tenant: default", id="default-unquoted"),
    pytest.param("tenant: tenant-a", id="tenant-a"),
    pytest.param(None, id="omitted-key"),
    pytest.param("tenant: null", id="null"),
    pytest.param("tenant:", id="bare-empty"),
    pytest.param('tenant: "   "', id="spaces-only"),
    pytest.param("tenant: 0", id="int-zero"),
]


@pytest.mark.parametrize("vault_state", VAULT_STATE_PARAMS)
@pytest.mark.parametrize("tenant_line", POSITIVE_SIDECARS)
def test_canonical_empty_sidecar_tenant_builds_across_vault_states(
    tmp_path: Path,
    parser: str,
    vault_state: _VaultState,
    tenant_line: str,
) -> None:
    _ = parser
    root = tmp_path / "vault"
    _write_vault(root, vault_state, tenant_line)
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(database)

    with sqlite3.connect(database) as connection:
        note_row = connection.execute(
            "SELECT tenant, privacy FROM objects WHERE ref = ?",
            (NOTE_REF,),
        ).fetchone()
        assert note_row == ("", "shared")

        if vault_state.memory_id is not None:
            memory_row = connection.execute(
                "SELECT kind, tenant FROM objects WHERE ref = ?",
                (f"mem:{vault_state.memory_id}",),
            ).fetchone()
            assert memory_row == (vault_state.expected_kind, vault_state.expected_tenant)
        else:
            memory_rows = connection.execute(
                "SELECT ref FROM objects WHERE kind IN ('memory', 'event')"
            ).fetchall()
            assert memory_rows == []

        links = connection.execute(
            "SELECT relation, dst, origin FROM links WHERE src = ?",
            (NOTE_REF,),
        ).fetchall()
        assert ("about", CONCEPT_REF, "authored") in links

    _assert_no_sentinel_in_db(database, SIDECAR_BODY_SENTINEL)


@pytest.mark.parametrize("vault_state", VAULT_STATE_PARAMS)
@pytest.mark.parametrize("tenant_line", NEGATIVE_SIDECARS)
def test_non_canonical_sidecar_tenant_fails_closed(
    tmp_path: Path,
    parser: str,
    vault_state: _VaultState,
    tenant_line: str | None,
) -> None:
    _ = parser
    root = tmp_path / "vault"
    _write_vault(root, vault_state, tenant_line)
    database = tmp_path / "catalog.sqlite3"

    with pytest.raises(CatalogError, match=r"^invalid_note_sidecar$") as exc_info:
        CatalogBuilder(root).build(database)

    assert not database.exists()
    assert SIDECAR_BODY_SENTINEL not in str(exc_info.value)


@pytest.mark.parametrize("vault_state", REBUILD_VAULT_STATES)
@pytest.mark.parametrize("tenant_line", REBUILD_NEGATIVE_SIDECARS)
def test_invalid_sidecar_tenant_rebuild_preserves_existing_catalog(
    tmp_path: Path,
    parser: str,
    vault_state: _VaultState,
    tenant_line: str | None,
) -> None:
    _ = parser
    root = tmp_path / "vault"
    _write_vault(root, vault_state, 'tenant: ""')
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(database)
    before = database.read_bytes()

    _write_sidecar(root, tenant_line)
    with pytest.raises(CatalogError, match=r"^invalid_note_sidecar$") as exc_info:
        CatalogBuilder(root).build(database)

    assert SIDECAR_BODY_SENTINEL not in str(exc_info.value)
    assert database.read_bytes() == before

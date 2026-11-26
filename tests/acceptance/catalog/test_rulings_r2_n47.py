"""070-N47: a confirmed sidecar's tenant is the vault's canonical tenant ``""``.

Item: 070-N47 (Leo 2026-11-25 contract text; Leo 2026-11-26 ruling "守契约，改测试").

Contract (inbox version is authoritative): ``<inbox>/contracts/catalog-store-v1.md``
§5 -- "``tenant`` is required in a confirmed sidecar and uses the vault's
canonical tenant value (Leo 2026-11-25, 070-N47). The canonical value is the
vault's default tenant, the empty string ``""``; this release reads no vault
configuration key for it, so a single-tenant vault writes ``tenant: ""``.
``default`` is not an alias of ``""`` and is a tenant mismatch."  §7: an error
before ``os.replace`` leaves no new catalogue; §9: build failures exit nonzero.

What the contract fixes, and therefore what is asserted:

* sidecar ``tenant: ""`` builds, and the note row carries tenant ``""``;
* any other sidecar tenant (``default``, ``Default``, ``other``) fails the
  build, *independent of which tenants the vault's memories carry* -- the
  canonical value is fixed ("reads no vault configuration key"), it is not
  derived from the memories;
* a failed fresh build leaves no ``catalog.sqlite3`` and does not echo the
  sidecar body.

The contract does not name the machine code of a tenant mismatch, so the code
(``invalid_note_sidecar`` in the planner's note) is *not* asserted; only the
failure is.

Independence: written by the acceptance-test side from the contract only.  No
implementation source under ``src/`` or ``packages/*/src`` and no developer
report was read.  Every vault is synthetic under ``tmp_path``; child processes
get HOME/XDG inside ``tmp_path`` and no proxy variables.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any, Sequence

import pytest

_CLI = "import sys; from memfw.cli import app; sys.exit(app())"

VAULT_YAML = (
    "schema_version: 1\ncontent_format: markdown-frontmatter\ndefault_layer: current\n"
    "default_tier: hot\npermissions: propose_then_confirm\nhistory_keep: 2\n"
    "archive_keep_history: 1\nlog_keep_recent: 100\nbudget_level: 10MB\nbudget_mode: body\n"
    "budget_scope: hot\nanchor_always_hot: true\nkeyness_enabled: false\nkeyness_window: 20\n"
    "keyness_top_k: 5\nknowledge_protection_boost: 1.0\nauto_enforce_on_write: false\n"
)

NOTE_PATH = "alpha.md"
NOTE_REF = f"kh:{NOTE_PATH}"
BODY_MARK = "N47BODYMARK4Q"

MEMORY = (
    "---\nid: {mid}\ntitle: Memory {mid}\ncreated_at: '2026-11-23T00:00:00.000000Z'\n"
    "updated_at: '2026-11-23T00:00:00.000000Z'\nlayer: current\ntier: hot\n"
    "tenant: {tenant}\nsource: manual\nprovenance: human-authored\nanchor: null\ntags: []\n"
    "version: 1\nsummary: ''\nis_stub: false\narchive_ref: null\narchived_hash: null\n"
    "strength: 0.5\nreference_count: 0\nlast_access_interval_days: null\n"
    "manually_marked: false\ngroup_key: null\nrecorded_at: '2026-11-23T00:00:00.000000Z'\n"
    "---\n\nsynthetic memory body\n"
)


def yaml_str(value: str) -> str:
    """A double-quoted YAML scalar, so ``""`` stays the empty string."""
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def child_env(tmp_path: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env.update(
        HOME=str(home),
        XDG_DATA_HOME=str(home / ".local" / "share"),
        XDG_CONFIG_HOME=str(home / ".config"),
        XDG_CACHE_HOME=str(home / ".cache"),
    )
    for key in [k for k in env if k.startswith("MEMFW_CATALOG_")]:
        env.pop(key)
    return env


def run_cli(tmp_path: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-c", _CLI, *args],
        capture_output=True,
        text=True,
        env=child_env(tmp_path),
        cwd=str(tmp_path),
    )


def tail(proc: subprocess.CompletedProcess, n: int = 800) -> str:
    return f"exit={proc.returncode}\n" + (proc.stdout + "\n" + proc.stderr)[-n:]


def require_catalog_cli(tmp_path: Path) -> None:
    proc = run_cli(tmp_path, "catalog", "build", "--help")
    if proc.returncode != 0:
        pytest.fail(f"`memfw catalog build` 不可用（本 ref 未实现 catalog-store-v1）：\n{tail(proc)}")


def make_vault(root: Path, memory_tenants: Sequence[str], sidecar_tenant: str) -> Path:
    for name in ("memories", "notes", "note-meta", "_candidates/links"):
        (root / name).mkdir(parents=True, exist_ok=True)
    (root / "vault.yaml").write_text(VAULT_YAML, encoding="utf-8")
    for i, tenant in enumerate(memory_tenants):
        mid = f"m-{i}"
        (root / "memories" / f"{mid}.md").write_text(
            MEMORY.format(mid=mid, tenant=yaml_str(tenant)), encoding="utf-8"
        )
    (root / "notes" / NOTE_PATH).write_text(f"# Alpha\n\n{BODY_MARK} note body\n", encoding="utf-8")
    digest = hashlib.sha256(NOTE_PATH.encode("utf-8")).hexdigest()
    (root / "note-meta" / f"{digest}.md").write_text(
        f"---\npath: {NOTE_PATH}\ntenant: {yaml_str(sidecar_tenant)}\nprivacy: shared\nabout: []\n"
        f"---\n\n{BODY_MARK} sidecar body\n",
        encoding="utf-8",
    )
    return root


def build(tmp_path: Path, root: Path) -> subprocess.CompletedProcess:
    return run_cli(tmp_path, "catalog", "build", "--vault", str(root))


def note_rows(root: Path) -> list[dict[str, Any]]:
    db = root / "catalog.sqlite3"
    con = sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        cols = [r[1] for r in con.execute("PRAGMA table_info(objects)")]
        out = [dict(zip(cols, row)) for row in con.execute("SELECT * FROM objects")]
    finally:
        con.close()
    return [r for r in out if r.get("ref") == NOTE_REF]


#: The memory tenant sets the vault can carry.  The contract's canonical value
#: does not depend on them.
MEMORY_SETS = [
    pytest.param((), id="no-memories"),
    pytest.param(("",), id="mem-empty"),
    pytest.param(("default",), id="mem-default"),
    pytest.param(("", "default"), id="mem-empty+default"),
    pytest.param(("other",), id="mem-other"),
]

_N47_XFAIL = pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason=(
        "070-N47 待开发收紧：契约 catalog-store-v1 §5 规定旁车 tenant 只能是规范值 \"\"，"
        "`default` 不是 \"\" 的别名、属于 tenant mismatch，且本版不读任何 vault 配置键；"
        "实测 fix070r3/catalog @ 5ba8117a 在 vault 里有记忆带同一 tenant 时放行该旁车"
        "（实现偏差，不是契约不清）"
    ),
)

#: (memory set id, sidecar tenant) pairs measured on 5ba8117a to be accepted
#: although the contract requires a failure.  Filled in from the run, never by
#: reading the implementation.
_DEVIATIONS = {
    ("mem-default", "default"),
    ("mem-empty+default", "default"),
    ("mem-other", "other"),
}


def _mismatch_params() -> list[Any]:
    out = []
    for mem in MEMORY_SETS:
        for tenant in ("default", "Default", "other"):
            marks = [_N47_XFAIL] if (mem.id, tenant) in _DEVIATIONS else []
            out.append(pytest.param(mem.values[0], tenant, id=f"{mem.id}-sidecar-{tenant}", marks=marks))
    return out


@pytest.mark.parametrize("memory_tenants", MEMORY_SETS)
def test_n47_canonical_empty_sidecar_tenant_builds(tmp_path: Path, memory_tenants: Sequence[str]) -> None:
    """§5: ``tenant: ""`` is the canonical value; it builds and the note row keeps ``""``."""
    require_catalog_cli(tmp_path)
    root = make_vault(tmp_path / "v", memory_tenants, "")
    proc = build(tmp_path, root)
    assert proc.returncode == 0, f"记忆 tenant={list(memory_tenants)!r} + 旁车 tenant \"\" 应构建成功：\n{tail(proc)}"
    rows = note_rows(root)
    assert len(rows) == 1, f"笔记对象行数 {len(rows)}：{rows}"
    assert rows[0].get("tenant") == "", f"笔记行 tenant 应为 ''，实际 {rows[0].get('tenant')!r}"


@pytest.mark.parametrize(("memory_tenants", "sidecar_tenant"), _mismatch_params())
def test_n47_non_canonical_sidecar_tenant_fails_the_build(
    tmp_path: Path, memory_tenants: Sequence[str], sidecar_tenant: str
) -> None:
    """§5: any sidecar tenant other than ``""`` is a tenant mismatch, whatever the memories carry."""
    require_catalog_cli(tmp_path)
    root = make_vault(tmp_path / "v", memory_tenants, sidecar_tenant)
    proc = build(tmp_path, root)
    db = root / "catalog.sqlite3"
    stored = note_rows(root) if db.exists() else "<无 catalog.sqlite3>"
    assert proc.returncode != 0, (
        f"记忆 tenant={list(memory_tenants)!r} + 旁车 tenant {sidecar_tenant!r}：契约要求 tenant mismatch "
        f"构建失败，却成功；笔记行 {stored}\n{tail(proc)}"
    )
    assert not db.exists(), "失败的首次构建留下了 catalog.sqlite3（§7）"
    assert BODY_MARK not in proc.stdout + proc.stderr, f"错误输出带出了正文\n{tail(proc)}"

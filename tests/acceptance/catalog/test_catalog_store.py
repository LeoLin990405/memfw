"""M18: the metadata-only catalogue store (``catalog-store-v1``).

Contract: ``contracts/catalog-store-v1.md`` (v1.0, 2026-11-23), with
``contracts/catalog-v1.md`` (M17) as the companion value contract.

The suite is black box.  Nothing here reads an implementation source file:
every observation goes through the published surface only --

* the CLI ``memfw catalog build|status|export`` (contract section 9),
* the resulting ``catalog.sqlite3`` file (section 3), and
* the canonical export document (section 8).

No real vault, note tree, conversation store or private evaluation set is
touched: every input is synthetic and lives under ``tmp_path``.

Contract citations in the test names are line numbers of
``contracts/catalog-store-v1.md`` as of 2026-11-23 07:02.  Where the contract
fixes a literal (an error code, a JSON shape, a serialization) the assertion
is hard.  Where the contract only states an intention and does not fix the
observable value, the test is marked ``xfail(strict=False)`` or ``skip`` with
the reason spelled out, so that the gap is reported instead of hidden.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import subprocess
import sys
import unicodedata
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

# ---------------------------------------------------------------------------
# contract literals
# ---------------------------------------------------------------------------

#: section 8: the export document's ``format`` value.
EXPORT_FORMAT = "memfw-catalog-export-v1"

#: section 3.3: the machine readable legacy-id failure code.
LEGACY_CONFLICT_CODE = "legacy_id_conflict"

#: section 3.4: the machine readable accounting failure code.
ACCOUNTING_MISMATCH_CODE = "projection_accounting_mismatch"

#: section 1 and 3.1: fields the catalogue must never carry.
BODY_FIELD_NAMES = frozenset({"body", "text", "content", "markdown", "transcript", "excerpt"})

#: section 8: the exact serialization of the export document.
CANONICAL_JSON_KWARGS = {
    "sort_keys": True,
    "ensure_ascii": False,
    "separators": (",", ":"),
    "allow_nan": False,
}

HEX64_RE = re.compile(r"\A[0-9a-f]{64}\Z")

#: The five application tables the contract requires (section 3).
REQUIRED_TABLES = ("objects", "links", "legacy_ids", "projections", "tombstones")

#: Unique markers.  They appear in note bodies, memory bodies and sidecar
#: bodies, never in metadata, so a leak into the catalogue is unambiguous.
ALPHA_BODY_MARK = "ALPHABODYMARK7Q2X"
BETA_BODY_MARK = "BETABODYMARK7Q2X"
MEMORY_BODY_MARK = "MEMORYBODYMARK7Q2X"
SIDECAR_BODY_MARK = "SIDECARBODYMARK7Q2X"

#: Which spelling of a note path the sidecar uses.
#:
#: catalog-store-v1 §5 (the 07:18 inbox version, the basis of this suite) fixes
#: the *vault-relative* path: "``path`` is the NFC-normalized, vault-relative
#: POSIX path of the note" and the sidecar file name is
#: ``note-meta/<sha256(path)>.md``.  The implementation (kimi/catalog
#: 648022c8) resolves the sidecar against the *notes root* instead
#: (``<vault>/notes/``) and demands that the frontmatter carries the same
#: spelling, so the sidecar of ``notes/alpha.md`` has to be
#: ``note-meta/<sha256("alpha.md")>.md`` with ``path: alpha.md``; with the
#: contract's spelling the build stops with
#: ``{"code": "unknown_note_sidecar"}``.  The exported note ref agrees with
#: the implementation (``kh:alpha.md``, not ``kh:notes/alpha.md``).
#:
#: The behaviour assertions below therefore build their fixtures with
#: ``SIDECAR_PATH_CONVENTION = "notes-root-relative"`` so that they really run
#: and check the rest of M18.  The contract's literal spelling stays pinned by
#: ``test_the_sidecar_path_is_the_vault_relative_path_the_contract_fixes``,
#: which is red until the contract and the implementation agree.
SIDECAR_PATH_CONVENTION = "notes-root-relative"

#: The spelling catalog-store-v1 §5 fixes.
VAULT_RELATIVE_PATH_CONVENTION = "vault-relative"


def sidecar_path(note_file: str, convention: str = SIDECAR_PATH_CONVENTION) -> str:
    """The note path as a sidecar of that convention spells it."""
    if convention == VAULT_RELATIVE_PATH_CONVENTION:
        return note_file
    if convention == SIDECAR_PATH_CONVENTION:
        prefix = "notes/"
        return note_file[len(prefix):] if note_file.startswith(prefix) else note_file
    raise ValueError(f"unknown sidecar path convention: {convention!r}")


#: Where the note files live inside the vault: the builder reads the notes tree
#: from ``<vault>/notes/``.
ALPHA_NOTE_FILE = "notes/alpha.md"
BETA_NOTE_FILE = "notes/beta.md"
#: The note path as the sidecar spells it under SIDECAR_PATH_CONVENTION.
ALPHA_NOTE_PATH = sidecar_path(ALPHA_NOTE_FILE)
BETA_NOTE_PATH = sidecar_path(BETA_NOTE_FILE)
ALPHA_HEADING = "Alpha"
BETA_HEADING = "Beta"

#: A vault configuration the existing product accepts (``memfw init`` writes
#: exactly these keys).  Unknown keys are tolerated by the product loader,
#: which is what makes the two hedge fixtures below possible.
VAULT_YAML = """schema_version: 1
content_format: markdown-frontmatter
default_layer: current
default_tier: hot
permissions: propose_then_confirm
history_keep: 2
archive_keep_history: 1
log_keep_recent: 100
budget_level: 10MB
budget_mode: body
budget_scope: hot
anchor_always_hot: true
keyness_enabled: false
keyness_window: 20
keyness_top_k: 5
knowledge_protection_boost: 1.0
auto_enforce_on_write: false
"""

MEMORY_TEMPLATE = """---
id: {mid}
title: {title}
created_at: '2026-11-23T00:00:00.000000Z'
updated_at: '2026-11-23T00:00:00.000000Z'
layer: current
tier: hot
tenant: {tenant_yaml}
source: manual
provenance: human-authored
anchor: null
tags:
{tags}version: 1
summary: ''
is_stub: false
archive_ref: null
archived_hash: null
strength: 0.5
reference_count: 0
last_access_interval_days: null
manually_marked: false
group_key: null
recorded_at: '2026-11-23T00:00:00.000000Z'
---

{body}
"""

SIDECAR_TEMPLATE = """---
path: {path}
tenant: {tenant_yaml}
privacy: {privacy}
about:
{about}---

{body}
"""


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------


def canonical_json(document: Any) -> bytes:
    """The serialization the contract fixes (section 8)."""
    return (json.dumps(document, **CANONICAL_JSON_KWARGS) + "\n").encode("utf-8")


def sha256_bytes(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


def sha256_file(path: Path) -> str:
    return sha256_bytes(path.read_bytes())


def nfc(text: str) -> str:
    return unicodedata.normalize("NFC", text)


def sidecar_digest(rel_path: str) -> str:
    """Section 5: the filename digest of a sidecar.

    The contract digests the *NFC normalized* path, so the helper normalizes
    here as well.  Note that macOS normalizes file names to NFD in the file
    system, which makes "does the implementation normalize?" undecidable on
    this machine for non-ASCII paths.
    """
    return sha256_bytes(nfc(rel_path).encode("utf-8"))


def yaml_tenant(tenant: str) -> str:
    """The tenant as a double-quoted YAML scalar.

    catalog-store-v1 §5 (070-N47): the canonical tenant is ``""`` and a
    single-tenant vault writes ``tenant: ""``; a bare ``tenant:`` would be
    YAML null, so the value is always quoted.
    """
    return json.dumps(tenant, ensure_ascii=False)


def _as_text(raw: bytes) -> str:
    return raw.decode("utf-8", "replace")


def _tail(proc: subprocess.CompletedProcess, limit: int = 1500) -> str:
    return _as_text(proc.stdout + b"\n" + proc.stderr)[-limit:]


# ---------------------------------------------------------------------------
# CLI driver
# ---------------------------------------------------------------------------

_CLI_BOOTSTRAP = "import sys; from memfw.cli import app; sys.exit(app())"


def run_cli(
    args: Sequence[str],
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    """Run the published CLI in a child process.

    The child inherits ``PYTHONPATH``, so the run uses the code of the ref
    under test, exactly like ``run_at_ref.sh`` does.
    """
    full_env = dict(os.environ)
    if env:
        full_env.update(env)
    return subprocess.run(
        [sys.executable, "-c", _CLI_BOOTSTRAP, *[str(a) for a in args]],
        cwd=None if cwd is None else str(cwd),
        env=full_env,
        capture_output=True,
    )


@pytest.fixture(scope="session")
def catalog_cli() -> bool:
    """Section 9: the package exposes the ``memfw catalog`` commands.

    On a ref without the implementation every test in this module fails with
    a readable reason instead of being silently skipped.
    """
    proc = run_cli(["catalog", "--help"])
    if proc.returncode != 0:
        pytest.fail(
            "`memfw catalog` 不可用（catalog-store-v1 §9 要求 PANEL_OPS 提供 "
            "build|status|export）。当前 ref 上没有 M18 实现：\n" + _tail(proc)
        )
    return True


@pytest.fixture(scope="session")
def contract_package() -> Any:
    """The M17 value contract, needed to recompute the authority head.

    A missing package is a *failure*, not a skip: the task book requires the
    suite to fail on the baseline, and a skip would turn "the feature is
    missing" into a silent pass.
    """
    try:
        import memfw_catalog_contract
    except ModuleNotFoundError as exc:  # pragma: no cover - depends on the ref
        pytest.fail(f"catalog-v1 契约包在本 ref 上不可用：{exc}")
    return memfw_catalog_contract


# ---------------------------------------------------------------------------
# the synthetic vault
# ---------------------------------------------------------------------------


class SyntheticVault:
    """A throwaway vault under ``tmp_path``; nothing else is ever read."""

    def __init__(self, root: Path) -> None:
        self.root = root
        for name in ("memories", "notes", "note-meta", "_candidates/links"):
            (root / name).mkdir(parents=True, exist_ok=True)
        self.write_config(VAULT_YAML)

    # -- configuration ----------------------------------------------------

    def write_config(self, text: str) -> None:
        (self.root / "vault.yaml").write_text(text, encoding="utf-8")

    def set_vault_defaults(self, tenant: str, privacy: str) -> None:
        """The product's own vault.yaml keys for the note defaults.

        catalog-store-v1 §3.1 says missing note tenant/privacy "follows vault
        defaults" but fixes no key name, so the product's documented keys are
        used:

        * ``legacy_privacy_default`` -- docs/READONLY-SERVICE-UPGRADE.md:52
          (top level);
        * ``runtime.recall.notes.tenant`` -- docs/ports-and-recall.md:846.

        The second one is a **nested** YAML path in the product (the loader
        reads ``config["runtime"]["recall"]["notes"]["tenant"]``), so it is
        written nested here.  Writing it as a literal dotted key would never be
        read by the product and would silently weaken this probe.
        """
        text = (self.root / "vault.yaml").read_text(encoding="utf-8")
        text += (
            f"legacy_privacy_default: {privacy}\n"
            "runtime:\n"
            "  recall:\n"
            "    notes:\n"
            f"      tenant: {tenant}\n"
        )
        self.write_config(text)

    # -- L0 inputs --------------------------------------------------------

    def add_memory(
        self,
        mid: str,
        *,
        tags: Sequence[str] = (),
        tenant: str = "",
        body: str = MEMORY_BODY_MARK,
    ) -> Path:
        tag_block = "".join(f"  - {tag}\n" for tag in tags) if tags else "  []\n"
        text = MEMORY_TEMPLATE.format(
            mid=mid, title=f"Memory {mid}", tenant_yaml=yaml_tenant(tenant), tags=tag_block, body=body
        )
        path = self.root / "memories" / f"{mid}.md"
        path.write_text(text, encoding="utf-8")
        return path

    def add_note(self, rel_path: str, *, heading: str, body: str) -> Path:
        path = self.root / rel_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"# {heading}\n\n{body}\n", encoding="utf-8")
        return path

    def add_sidecar(
        self,
        note_file: str,
        *,
        tenant: str = "",
        privacy: str = "shared",
        about: Sequence[str] = (),
        body: str = "",
        convention: str = SIDECAR_PATH_CONVENTION,
        spelled_path: str | None = None,
        digest_path: str | None = None,
    ) -> Path:
        """Write ``note-meta/<sha256(path)>.md`` (section 5).

        ``spelled_path`` overrides the path written into the frontmatter (and
        used for the file name); ``digest_path`` overrides only the digest
        input, which is how the "wrong digest" case is built.
        """
        spelled = spelled_path if spelled_path is not None else sidecar_path(note_file, convention)
        digest_input = digest_path if digest_path is not None else spelled
        about_block = "".join(f"  - {item}\n" for item in about) if about else "  []\n"
        text = SIDECAR_TEMPLATE.format(
            path=spelled, tenant_yaml=yaml_tenant(tenant), privacy=privacy, about=about_block, body=body
        )
        digest = sidecar_digest(digest_input)
        path = self.root / "note-meta" / f"{digest}.md"
        path.write_text(text, encoding="utf-8")
        return path

    def add_candidates(self, name: str, rows: Sequence[Any]) -> Path:
        """Write ``_candidates/links/<name>`` (section 6)."""
        path = self.root / "_candidates" / "links" / name
        lines = []
        for row in rows:
            lines.append(row if isinstance(row, str) else json.dumps(row, ensure_ascii=False))
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        return path

    # -- outputs ----------------------------------------------------------

    def database(self) -> Path:
        return self.root / "catalog.sqlite3"

    def relative_files(self) -> list[str]:
        out = []
        for path in sorted(self.root.rglob("*")):
            if path.is_file():
                out.append(str(path.relative_to(self.root)).replace(os.sep, "/"))
        return out


@pytest.fixture
def vault(tmp_path: Path) -> SyntheticVault:
    """A vault with two memories, two notes, sidecars and one candidate file."""
    v = SyntheticVault(tmp_path / "vault")
    v.add_memory("m-alpha", tags=("fleet_path:alpha",))
    v.add_memory("m-beta", tags=("fleet_path:beta",))
    v.add_note(
        ALPHA_NOTE_FILE,
        heading=ALPHA_HEADING,
        body=f"{ALPHA_BODY_MARK} records a plain observation.",
    )
    v.add_note(
        BETA_NOTE_FILE,
        heading=BETA_HEADING,
        body=f"{BETA_BODY_MARK} records another observation.",
    )
    v.add_sidecar(
        ALPHA_NOTE_PATH,
        tenant="",
        privacy="shared",
        about=("concept:example",),
        body=SIDECAR_BODY_MARK,
    )
    v.add_sidecar(BETA_NOTE_FILE, tenant="", privacy="local-private", about=())
    v.add_candidates(
        "batch.jsonl",
        [
            {
                "relation": "cites",
                "src": "mem:m-alpha",
                "dst": f"kh:{ALPHA_NOTE_PATH}#{ALPHA_HEADING}",
                "origin": "candidate",
                "weight": 0.5,
                "evidence": {"producer": "acceptance-test"},
                "valid_from": None,
                "valid_to": None,
                "epistemic_max": None,
            }
        ],
    )
    return v


# ---------------------------------------------------------------------------
# build / export / status drivers
# ---------------------------------------------------------------------------


def build(
    vault: SyntheticVault,
    *,
    database: Path | None = None,
    extra: Sequence[str] = (),
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess:
    args = ["catalog", "build", "--vault", str(vault.root)]
    if database is not None:
        args += ["--database", str(database)]
    args += list(extra)
    return run_cli(args, cwd=vault.root, env=env)


def export(
    vault: SyntheticVault,
    *,
    database: Path | None = None,
) -> subprocess.CompletedProcess:
    args = ["catalog", "export", "--vault", str(vault.root)]
    if database is not None:
        args += ["--database", str(database)]
    return run_cli(args, cwd=vault.root)


def status(
    vault: SyntheticVault,
    *,
    database: Path | None = None,
) -> subprocess.CompletedProcess:
    args = ["catalog", "status", "--vault", str(vault.root)]
    if database is not None:
        args += ["--database", str(database)]
    return run_cli(args, cwd=vault.root)


def expect_build_ok(proc: subprocess.CompletedProcess) -> None:
    assert proc.returncode == 0, f"build 应当成功，却退出码 {proc.returncode}:\n{_tail(proc)}"


def export_document(vault: SyntheticVault, *, database: Path | None = None) -> Any:
    proc = export(vault, database=database)
    assert proc.returncode == 0, f"export 应当成功，却退出码 {proc.returncode}:\n{_tail(proc)}"
    try:
        return json.loads(proc.stdout.decode("utf-8"))
    except Exception as exc:  # pragma: no cover - failure path
        raise AssertionError(f"export stdout 不是合法 JSON：{exc}\n{_tail(proc)}") from exc


# ---------------------------------------------------------------------------
# sqlite helpers (read only)
# ---------------------------------------------------------------------------


def _connect_ro(database: Path) -> sqlite3.Connection:
    uri = database.resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True)


def db_tables(database: Path) -> list[str]:
    if not database.exists():
        return []
    con = _connect_ro(database)
    try:
        rows = con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
    finally:
        con.close()
    return [row[0] for row in rows]


def db_columns(database: Path, table: str) -> list[str]:
    con = _connect_ro(database)
    try:
        return [row[1] for row in con.execute(f'PRAGMA table_info("{table}")')]
    finally:
        con.close()


def db_rows(database: Path, table: str) -> list[dict[str, Any]]:
    if table not in db_tables(database):
        return []
    columns = db_columns(database, table)
    con = _connect_ro(database)
    try:
        rows = con.execute(f'SELECT * FROM "{table}"').fetchall()
    finally:
        con.close()
    return [dict(zip(columns, row, strict=False)) for row in rows]


def object_rows(database: Path) -> list[dict[str, Any]]:
    return db_rows(database, "objects")


def link_rows(database: Path) -> list[dict[str, Any]]:
    return db_rows(database, "links")


def projection_rows(database: Path) -> list[dict[str, Any]]:
    return db_rows(database, "projections")


# ---------------------------------------------------------------------------
# spy: patch the contract package inside the child process
# ---------------------------------------------------------------------------

_SPY_SITECUSTOMIZE = '''
import json, os, sys

_target = os.environ.get("CS_SPY_FILE")
if _target:
    try:
        import memfw_catalog_contract as _contract
    except Exception:
        _contract = None
    if _contract is not None:
        def _record(payload):
            try:
                with open(_target, "a", encoding="utf-8") as _fh:
                    _fh.write(json.dumps(payload, ensure_ascii=False) + "\\n")
            except Exception:
                pass

        _orig_head = getattr(_contract, "authority_content_head", None)
        if _orig_head is not None:
            def _head_spy(*args, **kwargs):
                files = args[0] if args else kwargs.get("files")
                meta = args[1] if len(args) > 1 else kwargs.get("meta_items_sha256")
                safe = []
                try:
                    items = files.items() if hasattr(files, "items") else files
                    for key, value in items:
                        if isinstance(value, (bytes, bytearray)):
                            safe.append([str(key), "bytes:" + bytes(value).hex()])
                        else:
                            safe.append([str(key), value])
                except Exception:
                    safe = []
                result = _orig_head(*args, **kwargs)
                _record(
                    {
                        "kind": "authority_content_head",
                        "files": safe,
                        "meta": meta if isinstance(meta, (str, type(None))) else str(meta),
                        "result": result,
                    }
                )
                return result

            _contract.authority_content_head = _head_spy

        _orig_validate = getattr(_contract.ProjectionRecord, "validate", None)
        if _orig_validate is not None:
            def _validate_spy(self, *args, **kwargs):
                denominator = args[0] if args else kwargs.get("projected_objects")
                _record({"kind": "ProjectionRecord.validate", "denominator": denominator})
                return _orig_validate(self, *args, **kwargs)

            _contract.ProjectionRecord.validate = _validate_spy
'''


def build_with_spy(
    vault: SyntheticVault,
    spy_root: Path,
    *,
    database: Path | None = None,
) -> tuple[subprocess.CompletedProcess, list[dict[str, Any]]]:
    """Build while recording calls into the M17 contract package."""
    site_dir = spy_root / "site"
    site_dir.mkdir(parents=True, exist_ok=True)
    (site_dir / "sitecustomize.py").write_text(_SPY_SITECUSTOMIZE, encoding="utf-8")
    spy_file = spy_root / "spy.jsonl"
    env = {
        "PYTHONPATH": os.pathsep.join(
            [str(site_dir)] + ([os.environ["PYTHONPATH"]] if os.environ.get("PYTHONPATH") else [])
        ),
        "CS_SPY_FILE": str(spy_file),
    }
    proc = build(vault, database=database, env=env)
    calls: list[dict[str, Any]] = []
    if spy_file.exists():
        for line in spy_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line:
                calls.append(json.loads(line))
    return proc, calls


# ---------------------------------------------------------------------------
# error payload helpers
# ---------------------------------------------------------------------------


def _json_payload(proc: subprocess.CompletedProcess) -> Any:
    """The machine readable error the CLI printed, wherever it printed it."""
    blob = _as_text(proc.stdout) + "\n" + _as_text(proc.stderr)
    decoder = json.JSONDecoder()
    for index, char in enumerate(blob):
        if char not in "{[":
            continue
        try:
            payload, _ = decoder.raw_decode(blob[index:])
        except ValueError:
            continue
        if isinstance(payload, dict):
            return payload
    raise AssertionError(f"输出里没有机器可读 JSON：\n{_tail(proc)}")


def _conflict_entries(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Normalize the conflict list of both documented shapes.

    The contract (section 3.3) documents ``{"legacy_id": ..., "refs": [...]}``.
    The task brief documents ``{"legacy_id": ..., "existing_ref": ...,
    "incoming_ref": ...}``.  Both are accepted here; the shared invariants are
    asserted, the difference is reported to the parent.
    """
    entries = []
    for raw in payload.get("conflicts", []):
        entry = {"legacy_id": raw.get("legacy_id"), "refs": set()}
        if isinstance(raw.get("refs"), list):
            entry["refs"] = {str(ref) for ref in raw["refs"]}
        else:
            for key in ("existing_ref", "incoming_ref"):
                if raw.get(key) is not None:
                    entry["refs"].add(str(raw[key]))
        entry["raw"] = raw
        entries.append(entry)
    return entries


def _all_keys(payload: Any) -> set[str]:
    keys: set[str] = set()
    if isinstance(payload, dict):
        for key, value in payload.items():
            keys.add(str(key))
            keys |= _all_keys(value)
    elif isinstance(payload, list):
        for item in payload:
            keys |= _all_keys(item)
    return keys


# ===========================================================================
# A. table structure and invariants  (sections 3, 3.1, 3.4)
# ===========================================================================


def test_the_five_application_tables_exist(catalog_cli, vault: SyntheticVault) -> None:
    """Section 3: objects, links, legacy_ids, projections, tombstones."""
    proc = build(vault)
    expect_build_ok(proc)
    tables = db_tables(vault.database())
    for name in REQUIRED_TABLES:
        assert name in tables, f"缺少契约要求的表 {name}；实际有 {tables}"


def test_no_table_carries_a_body_field(catalog_cli, vault: SyntheticVault) -> None:
    """Sections 1 and 3.1: no body/text/content/markdown/transcript/excerpt."""
    proc = build(vault)
    expect_build_ok(proc)
    for table in db_tables(vault.database()):
        for column in db_columns(vault.database(), table):
            lowered = column.lower()
            assert lowered not in BODY_FIELD_NAMES, f"{table}.{column} 是被禁止的正文字段"
            assert "excerpt" not in lowered, f"{table}.{column} 含 excerpt"
            for suffix in ("_body", "_text", "_content", "_markdown", "_transcript"):
                assert not lowered.endswith(suffix), f"{table}.{column} 以 {suffix} 结尾"


def test_no_l0_body_text_reaches_the_database_file(catalog_cli, vault: SyntheticVault) -> None:
    """Sections 1 and 3.1: the catalogue stores metadata and hashes only."""
    proc = build(vault)
    expect_build_ok(proc)
    blob = vault.database().read_bytes()
    for marker in (ALPHA_BODY_MARK, BETA_BODY_MARK, MEMORY_BODY_MARK, SIDECAR_BODY_MARK):
        assert marker.encode("ascii") not in blob, f"正文标记 {marker} 泄漏进了目录库"


def test_content_hash_is_the_sha256_of_the_note_file_not_the_sidecar(
    catalog_cli, vault: SyntheticVault
) -> None:
    """Sections 2.1 and 3.1: content_hash is the exact authoritative bytes."""
    proc = build(vault)
    expect_build_ok(proc)
    note_hashes = {
        sha256_file(vault.root / ALPHA_NOTE_FILE): ALPHA_NOTE_PATH,
        sha256_file(vault.root / BETA_NOTE_FILE): BETA_NOTE_PATH,
    }
    sidecar_hashes = {
        sha256_file(path) for path in (vault.root / "note-meta").glob("*.md")
    }
    note_objects = [
        row
        for row in object_rows(vault.database())
        if str(row.get("kind")) == "note" or str(row.get("ref", "")).startswith("kh:")
    ]
    assert note_objects, "目录库里没有任何笔记对象，无法校验 content_hash"
    for row in note_objects:
        content_hash = str(row.get("content_hash") or "")
        assert HEX64_RE.match(content_hash), f"content_hash 不是 64 位小写 hex：{content_hash!r}"
        assert content_hash in note_hashes, (
            f"{row.get('ref')} 的 content_hash 既不是笔记文件的哈希，"
            f"也不是任何旁车文件的哈希"
        )
        assert content_hash not in sidecar_hashes, "content_hash 取的是旁车文件而不是笔记"


def test_note_tenant_and_privacy_come_from_the_sidecar(catalog_cli, vault: SyntheticVault) -> None:
    """Section 3.1: privacy uses the canonical vocabulary, never the prose."""
    proc = build(vault)
    expect_build_ok(proc)
    rows = [
        row
        for row in object_rows(vault.database())
        if ALPHA_NOTE_PATH in str(row.get("ref", ""))
    ]
    assert rows, "没有找到 alpha 笔记的对象行"
    for row in rows:
        assert row.get("tenant") == "", f"tenant 不是旁车里的规范值 ''（070-N47）：{row.get('tenant')!r}"
        assert row.get("privacy") == "shared", f"privacy 不是旁车里的值：{row.get('privacy')!r}"
    for row in object_rows(vault.database()):
        assert row.get("privacy") in (None, "public", "shared", "local-private", "unknown"), (
            f"privacy 不是规范词表里的值：{row.get('privacy')!r}"
        )


@pytest.mark.xfail(
    strict=False,
    reason=(
        "契约 §3.1（:93-94）只说『follows vault defaults』，没有规定默认值的键名；"
        "实测实现对无旁车笔记硬编码 tenant='' / privacy='local-private'"
        "（与产品默认值一致，缺省时不算违反 fail closed，但 vault 一旦设了默认值"
        "就会和产品其余部分不一致）；以下 16 个键名实测全部无效（数目以枚举为准）："
        "default_tenant/tenant/note_tenant/notes_tenant/default_note_tenant/vault_tenant、"
        "default_privacy/privacy/note_privacy/notes_privacy/default_note_privacy/vault_privacy、"
        "legacy_privacy_default、"
        "runtime.recall.notes.tenant / runtime.recall.notes.legacy_privacy / "
        "runtime.recall.notes.root（后三个按产品文档的嵌套形状写，也按字面点号键写，"
        "两种形状都试过）"
    ),
)
def test_a_note_without_a_sidecar_follows_the_vault_defaults(
    catalog_cli, tmp_path: Path
) -> None:
    """Section 3.1: missing note tenant/privacy follows the vault defaults."""
    v = SyntheticVault(tmp_path / "vault-defaults")
    v.set_vault_defaults("default", "shared")
    v.add_note(ALPHA_NOTE_FILE, heading=ALPHA_HEADING, body=ALPHA_BODY_MARK)
    proc = build(v)
    expect_build_ok(proc)
    rows = [row for row in object_rows(v.database()) if ALPHA_NOTE_PATH in str(row.get("ref", ""))]
    assert rows, "没有找到 alpha 笔记的对象行"
    for row in rows:
        # 070-N47 (catalog-store-v1 §5): the vault's default tenant is the fixed
        # canonical "" and "this release reads no vault configuration key for
        # it", so the tenant key written above must not change the note tenant.
        assert row.get("tenant") == "", f"tenant 不是规范值 ''（070-N47，本版不读 vault 配置键）：{row.get('tenant')!r}"
        assert row.get("privacy") == "shared", f"privacy 没有走 vault 默认：{row.get('privacy')!r}"


def test_the_projection_accounting_invariant_holds(catalog_cli, vault: SyntheticVault) -> None:
    """Section 3.4: admitted + sum(skipped) == participating object count."""
    proc = build(vault)
    expect_build_ok(proc)
    projections = projection_rows(vault.database())
    if not projections:
        pytest.skip(
            "影子构建没有登记任何 projections 行（§3.4 与 §9 相互抵牾，见报告），"
            "无法观测对账不变量"
        )
    objects = object_rows(vault.database())
    for row in projections:
        counts = row.get("counts") or {}
        if isinstance(counts, str):
            counts = json.loads(counts)
        admitted = int(counts.get("admitted", 0))
        skipped = counts.get("skipped") or {}
        kind_set = row.get("kind_set") or []
        if isinstance(kind_set, str):
            kind_set = json.loads(kind_set)
        denominator = sum(1 for obj in objects if obj.get("kind") in set(kind_set))
        assert admitted + sum(int(v) for v in skipped.values()) == denominator, (
            f"投影 {row.get('name')!r} 对账失败：admitted={admitted} "
            f"skipped={skipped} 分母={denominator}"
        )


def test_the_builder_calls_projection_record_validate(catalog_cli, vault, tmp_path) -> None:
    """Section 3.4: the implementation must call ProjectionRecord.validate."""
    proc, calls = build_with_spy(vault, tmp_path / "spy")
    validate_calls = [c for c in calls if c.get("kind") == "ProjectionRecord.validate"]
    if not validate_calls:
        if not projection_rows(vault.database()):
            pytest.skip(
                "影子构建既没有登记 projections 行，也没有调用 validate"
                "（§3.4 要求必须调用，§9 又要求默认无投影副作用——见报告）"
            )
        pytest.fail(f"实现登记了 projections 行却没有调用 ProjectionRecord.validate：{_tail(proc)}")
    for call in validate_calls:
        assert isinstance(call.get("denominator"), int), (
            f"validate 的分母不是整数：{call.get('denominator')!r}"
        )


def test_an_empty_projection_has_a_zero_denominator(catalog_cli, vault: SyntheticVault) -> None:
    """Section 3.4: an empty projection has denominator zero, skipped is not omitted."""
    proc = build(vault)
    expect_build_ok(proc)
    projections = projection_rows(vault.database())
    if not projections:
        pytest.skip("影子构建没有登记 projections 行，无法观测空投影（§3.4 与 §9 的抵牾）")
    objects = object_rows(vault.database())
    empty_found = False
    for row in projections:
        counts = row.get("counts") or {}
        if isinstance(counts, str):
            counts = json.loads(counts)
        kind_set = row.get("kind_set") or []
        if isinstance(kind_set, str):
            kind_set = json.loads(kind_set)
        if sum(1 for obj in objects if obj.get("kind") in set(kind_set)) != 0:
            continue
        empty_found = True
        assert "skipped" in counts, "空投影把 skipped 整个省略了"
        assert counts.get("skipped") in ({}, None), (
            f"空投影的 skipped 不是空：{counts.get('skipped')}"
        )
        assert int(counts.get("admitted", 0)) == 0
    if not empty_found:
        pytest.skip("本次构建没有空投影可观测")


def test_the_accounting_mismatch_code_is_the_one_the_contract_fixes(
    catalog_cli, contract_package
) -> None:
    """Section 3.4: the mismatch is reported as projection_accounting_mismatch."""
    record_cls = contract_package.ProjectionRecord
    fields = {f.name for f in record_cls.__dataclass_fields__.values()}
    values: dict[str, Any] = {
        "name": "acceptance",
        "kind_set": ("memory",),
        "generation": 1,
        "built_at": datetime(2026, 11, 23, tzinfo=UTC),
        "authority_head": "a" * 64,
        "embedder_fingerprint": "b" * 64,
        "counts": {"admitted": 1, "skipped": {}},
        "status": "ok",
    }
    kwargs = {name: values[name] for name in fields if name in values}
    try:
        record = record_cls(**kwargs)
    except Exception as exc:  # pragma: no cover - depends on the contract package
        pytest.skip(f"无法按契约字段构造 ProjectionRecord（字段：{sorted(fields)}）：{exc}")
    with pytest.raises(ValueError, match=ACCOUNTING_MISMATCH_CODE):
        record_cls.validate(record, 0)  # type: ignore[attr-defined]


@pytest.mark.skip(reason="黑盒无法注入计数不一致：契约没有规定可注入的接口")
def test_an_accounting_mismatch_aborts_the_build_and_keeps_the_old_catalogue(
    catalog_cli, vault: SyntheticVault
) -> None:
    """Section 3.4: a mismatch aborts the build and preserves the old catalogue."""
    raise AssertionError("unreachable")


def test_conversations_never_enter_the_catalogue(catalog_cli, vault: SyntheticVault) -> None:
    """Sections 2.1 and 3.4: conversations stay out of the catalogue and counts."""
    (vault.root / "conversations.sqlite").write_bytes(b"")
    proc = build(vault)
    expect_build_ok(proc)
    for row in object_rows(vault.database()):
        assert not str(row.get("ref", "")).startswith("conv:"), "会话对象进了目录库"
    for row in link_rows(vault.database()):
        for key in ("src", "dst"):
            assert not str(row.get(key, "")).startswith("conv:"), "会话端点进了 links"


# ===========================================================================
# B. legacy id conflicts  (section 3.3)
# ===========================================================================


def _conflicting_vault(tmp_path: Path, name: str) -> SyntheticVault:
    v = SyntheticVault(tmp_path / name)
    v.add_memory("m-alpha", tags=("fleet_path:dup",))
    v.add_memory("m-beta", tags=("fleet_path:dup",))
    v.add_note(ALPHA_NOTE_FILE, heading=ALPHA_HEADING, body=ALPHA_BODY_MARK)
    v.add_sidecar(ALPHA_NOTE_FILE, tenant="", privacy="shared", about=())
    return v


def test_one_legacy_id_pointing_at_two_refs_aborts_the_build(
    catalog_cli, tmp_path: Path
) -> None:
    """Section 3.3: a legacy id claiming two refs is a conflict."""
    v = _conflicting_vault(tmp_path, "vault-conflict")
    proc = build(v)
    assert proc.returncode != 0, "旧编号冲突时构建必须失败"


def test_two_legacy_ids_for_one_ref_in_one_namespace_aborts_the_build(
    catalog_cli, tmp_path: Path
) -> None:
    """Section 3.3: within a namespace, ref is unique."""
    v = SyntheticVault(tmp_path / "vault-conflict2")
    v.add_memory("m-alpha", tags=("fleet_path:one", "fleet_path:two"))
    proc = build(v)
    assert proc.returncode != 0, "同一命名空间里两个旧编号指向同一个 ref 时构建必须失败"


def test_the_conflict_error_has_exactly_the_documented_shape(
    catalog_cli, tmp_path: Path
) -> None:
    """Section 3.3: the machine readable failure, no other fields."""
    v = _conflicting_vault(tmp_path, "vault-conflict")
    proc = build(v)
    assert proc.returncode != 0
    payload = _json_payload(proc)
    assert set(payload) == {"code", "conflicts"}, (
        f"顶层字段不是 {{code, conflicts}}：{sorted(payload)}"
    )
    assert payload["code"] == LEGACY_CONFLICT_CODE, (
        f"错误码不是 {LEGACY_CONFLICT_CODE}：{payload['code']}"
    )
    entries = _conflict_entries(payload)
    assert entries, "冲突清单为空"
    for entry in entries:
        raw = entry["raw"]
        assert set(raw) in (
            {"legacy_id", "refs"},
            {"legacy_id", "existing_ref", "incoming_ref"},
        ), f"冲突条目的字段不是契约给定的形状：{sorted(raw)}"
        assert entry["legacy_id"], "冲突条目没有 legacy_id"
        assert entry["refs"], "冲突条目没有列出任何 ref"
        assert len(entry["refs"]) >= 2, f"冲突只列出了一个 ref：{raw}"


def test_the_conflict_list_is_sorted_and_deduplicated(catalog_cli, tmp_path: Path) -> None:
    """Sections 3.3 and 8: the conflict list is deterministic."""
    v = _conflicting_vault(tmp_path, "vault-conflict")
    proc = build(v)
    assert proc.returncode != 0
    payload = _json_payload(proc)
    ids = [entry["legacy_id"] for entry in _conflict_entries(payload)]
    assert ids == sorted(ids), f"冲突清单没有按 legacy_id 排序：{ids}"
    assert len(ids) == len(set(ids)), f"冲突清单里有重复条目：{ids}"
    for entry in _conflict_entries(payload):
        refs = entry["raw"].get("refs")
        if isinstance(refs, list):
            assert refs == sorted(refs), f"refs 没有排序：{refs}"
            assert len(refs) == len(set(refs)), f"refs 没有去重：{refs}"


def test_the_conflict_error_carries_no_source_text(catalog_cli, tmp_path: Path) -> None:
    """Sections 3.3 and 10: errors contain no source text or hash input."""
    v = _conflicting_vault(tmp_path, "vault-conflict")
    proc = build(v)
    assert proc.returncode != 0
    blob = _as_text(proc.stdout) + _as_text(proc.stderr)
    for marker in (MEMORY_BODY_MARK, ALPHA_BODY_MARK, "fleet_path:dup", "created_at"):
        assert marker not in blob, f"错误输出里出现了源文本片段 {marker!r}"
    payload = _json_payload(proc)
    forbidden = {
        "body",
        "text",
        "content",
        "markdown",
        "transcript",
        "excerpt",
        "frontmatter",
        "evidence",
    }
    assert not (_all_keys(payload) & forbidden), (
        f"错误 JSON 里出现了正文类字段：{_all_keys(payload)}"
    )


def test_a_conflicting_build_leaves_the_old_catalogue_untouched(
    catalog_cli, tmp_path: Path
) -> None:
    """Sections 3.3 and 7: the previous catalogue is neither replaced nor changed."""
    v = SyntheticVault(tmp_path / "vault-keepold")
    v.add_memory("m-alpha", tags=("fleet_path:alpha",))
    v.add_note(ALPHA_NOTE_FILE, heading=ALPHA_HEADING, body=ALPHA_BODY_MARK)
    v.add_sidecar(ALPHA_NOTE_FILE, tenant="", privacy="shared", about=())
    proc = build(v)
    expect_build_ok(proc)
    before = v.database().read_bytes()
    before_export = export(v).stdout

    v.add_memory("m-beta", tags=("fleet_path:alpha",))
    conflict = build(v)
    assert conflict.returncode != 0, "冲突构建必须失败"
    assert v.database().read_bytes() == before, "冲突构建改动了旧目录库"
    assert export(v).stdout == before_export, "冲突构建后旧目录库不再是原来那份"


# ===========================================================================
# C. export and determinism  (section 8)
# ===========================================================================


def test_the_export_document_has_exactly_six_top_level_keys(
    catalog_cli, vault: SyntheticVault
) -> None:
    """Section 8: the fixed top level shape (format, authority_head and five arrays)."""
    proc = build(vault)
    expect_build_ok(proc)
    document = export_document(vault)
    assert set(document) == {
        "format",
        "authority_head",
        "objects",
        "links",
        "legacy_ids",
        "projections",
        "tombstones",
    }, f"顶层键不是契约固定的 7 个：{sorted(document)}"
    assert document["format"] == EXPORT_FORMAT, (
        f"format 不是 {EXPORT_FORMAT}：{document['format']!r}"
    )
    assert HEX64_RE.match(str(document["authority_head"])), (
        f"authority_head 不是 64 位小写 hex：{document['authority_head']!r}"
    )


def test_the_export_bytes_are_the_contract_canonical_json(
    catalog_cli, vault: SyntheticVault
) -> None:
    """Section 8: the exact serialization and its digest."""
    proc = build(vault)
    expect_build_ok(proc)
    export_proc = export(vault)
    assert export_proc.returncode == 0, _tail(export_proc)
    raw = export_proc.stdout
    document = json.loads(raw.decode("utf-8"))
    assert raw == canonical_json(document), (
        "export stdout 不是契约固定的规范化 JSON"
        f"（期望 {canonical_json(document)[:120]!r}，实际 {raw[:120]!r}）"
    )
    assert raw.endswith(b"\n"), "规范化 JSON 末尾没有换行"


@pytest.mark.xfail(
    strict=False,
    reason=(
        "契约 §8 定义了摘要、§9 提到『its diagnostic digest』，但没有规定摘要打印在哪里、"
        "用什么格式；实测实现的 export 只输出规范化 JSON，不打印摘要"
    ),
)
def test_the_export_reports_the_digest_of_its_canonical_json(
    catalog_cli, vault: SyntheticVault
) -> None:
    """Section 8: the digest is SHA-256 of the canonical bytes, newline included."""
    expect_build_ok(build(vault))
    export_proc = export(vault)
    assert export_proc.returncode == 0, _tail(export_proc)
    digest = sha256_bytes(export_proc.stdout)
    blob = _as_text(export_proc.stdout) + _as_text(export_proc.stderr)
    assert digest in blob, "输出里没有出现规范化 JSON 的 SHA-256 摘要"


def test_the_export_excludes_volatile_fields(catalog_cli, vault: SyntheticVault) -> None:
    """Section 8: no timestamps, paths, rowids or host details in the export."""
    proc = build(vault)
    expect_build_ok(proc)
    document = export_document(vault)
    keys = _all_keys(document)
    assert "built_at" not in keys, "导出里出现了 built_at"
    assert "generation" not in keys, "导出里出现了 generation"
    for projection in document.get("projections", []):
        assert set(projection) <= {
            "name",
            "kind_set",
            "authority_head",
            "embedder_fingerprint",
            "counts",
        }, f"projections 成员里有契约之外的字段：{sorted(projection)}"
    for tombstone in document.get("tombstones", []):
        # §2.1 of the 07:18 inbox version says the tombstone time "is included
        # in the canonical export", while §8 excludes "tombstone observation
        # time" from the export: the same version contradicts itself.  Kimi's
        # 10:05 revision of the contract drops the §2.1 sentence (the time is
        # operational observation metadata and excluded).  This suite follows
        # the inbox version, so the time field is tolerated here; the
        # contradiction is a contract decision for Leo/Codex, not for the
        # implementation.
        assert set(tombstone) <= {"ref", "reason", "time"}, (
            f"tombstones 成员多了字段：{sorted(tombstone)}"
        )
    blob = canonical_json(document).decode("utf-8")
    for forbidden in (str(vault.root), str(vault.database()), "/tmp/", ".tmp"):
        assert forbidden not in blob, f"导出里出现了路径类内容 {forbidden!r}"


def test_the_export_arrays_use_the_contract_sorting(catalog_cli, vault: SyntheticVault) -> None:
    """Section 8: the fixed member order of every array."""
    proc = build(vault)
    expect_build_ok(proc)
    document = export_document(vault)

    objects = document["objects"]
    refs = [str(obj.get("ref")) for obj in objects]
    assert refs == sorted(refs), "objects 没有按 ref 排序"

    legacy = [(str(item.get("legacy_id")), str(item.get("ref"))) for item in document["legacy_ids"]]
    assert legacy == sorted(legacy), "legacy_ids 没有按 (legacy_id, ref) 排序"

    names = [str(item.get("name")) for item in document["projections"]]
    assert names == sorted(names), "projections 没有按 name 排序"

    tombstones = [
        (str(item.get("ref")), str(item.get("reason"))) for item in document["tombstones"]
    ]
    assert tombstones == sorted(tombstones), "tombstones 没有按 (ref, reason) 排序"

    links = [
        (
            str(item.get("relation")),
            str(item.get("src")),
            str(item.get("dst")),
            str(item.get("origin")),
        )
        for item in document["links"]
    ]
    assert links == sorted(links), "links 没有按 (relation, src, dst, origin, …) 排序"


def test_absent_optional_values_use_the_fixed_defaults(
    catalog_cli, vault: SyntheticVault
) -> None:
    """Section 8: structurally absent optional values are not omitted at random."""
    proc = build(vault)
    expect_build_ok(proc)
    document = export_document(vault)
    for link in document["links"]:
        for key in ("valid_from", "valid_to", "epistemic_max"):
            assert key in link, f"link 缺少契约固定的 {key} 键（应当是 null，而不是省略）"
    for legacy in document["legacy_ids"]:
        assert set(legacy) == {"legacy_id", "ref"}, f"legacy_ids 成员多了字段：{sorted(legacy)}"


def test_candidate_file_order_does_not_change_the_link_rows(
    catalog_cli, tmp_path: Path
) -> None:
    """Sections 6 and 8: the filesystem enumeration order is irrelevant."""
    rows = [
        {
            "relation": "cites",
            "src": "mem:m-alpha",
            "dst": f"kh:{ALPHA_NOTE_PATH}#{ALPHA_HEADING}",
            "origin": "candidate",
            "weight": 0.5,
            "evidence": {"producer": "acceptance-test"},
            "valid_from": None,
            "valid_to": None,
            "epistemic_max": None,
        },
        {
            "relation": "cites",
            "src": "mem:m-beta",
            "dst": f"kh:{BETA_NOTE_PATH}#{BETA_HEADING}",
            "origin": "candidate",
            "weight": 0.25,
            "evidence": {"producer": "acceptance-test"},
            "valid_from": None,
            "valid_to": None,
            "epistemic_max": None,
        },
    ]
    exports = []
    for index, order in enumerate((rows, list(reversed(rows)))):
        v = SyntheticVault(tmp_path / f"vault-order{index}")
        v.add_memory("m-alpha", tags=("fleet_path:alpha",))
        v.add_memory("m-beta", tags=("fleet_path:beta",))
        v.add_note(ALPHA_NOTE_FILE, heading=ALPHA_HEADING, body=ALPHA_BODY_MARK)
        v.add_note(BETA_NOTE_FILE, heading=BETA_HEADING, body=BETA_BODY_MARK)
        v.add_sidecar(ALPHA_NOTE_FILE, tenant="", privacy="shared", about=())
        v.add_sidecar(BETA_NOTE_FILE, tenant="", privacy="shared", about=())
        v.add_candidates("batch.jsonl", order)
        proc = build(v)
        expect_build_ok(proc)
        exports.append(export_document(v))
    assert exports[0]["links"] == exports[1]["links"], "候选文件顺序改变了 links 的内容或顺序"


def test_deleting_the_catalogue_and_rebuilding_reproduces_the_same_export(
    catalog_cli, vault: SyntheticVault
) -> None:
    """Section 8: byte identical canonical JSON and the same digest."""
    proc = build(vault)
    expect_build_ok(proc)
    first = export(vault).stdout
    vault.database().unlink()
    proc = build(vault)
    expect_build_ok(proc)
    second = export(vault).stdout
    assert first == second, "删库重建后的规范化 JSON 不一致"
    assert sha256_bytes(first) == sha256_bytes(second), "删库重建后的摘要不一致"


def test_a_conversation_store_is_outside_the_rebuild_identity(
    catalog_cli, vault: SyntheticVault
) -> None:
    """Section 8: conversations are outside the rebuild invariant."""
    proc = build(vault)
    expect_build_ok(proc)
    first = export(vault).stdout
    (vault.root / "conversations.sqlite").write_bytes(b"")
    proc = build(vault)
    expect_build_ok(proc)
    second = export(vault).stdout
    assert first == second, "会话库进入了重建不变量"


# ===========================================================================
# D. sidecars and candidates  (sections 5 and 6)
# ===========================================================================


def test_the_sidecar_path_is_the_vault_relative_path_the_contract_fixes(
    catalog_cli, tmp_path: Path
) -> None:
    """Section 5: the sidecar path is the *vault-relative* path of the note.

    catalog-store-v1 §5 (the 07:18 inbox version) fixes:

        ``path`` is the NFC-normalized, vault-relative POSIX path of the note
        ...
        The filename digest is lowercase SHA-256 of the UTF-8 bytes of exactly
        that path.

    so the sidecar of ``notes/alpha.md`` is
    ``note-meta/<sha256("notes/alpha.md")>.md`` with ``path: notes/alpha.md``.

    Minimal reproduction, black box (``memfw catalog build --vault`` only);
    the note file is ``notes/alpha.md`` in every row:

    | sidecar file name              | sidecar ``path:`` | build result |
    | ------------------------------ | ----------------- | ------------ |
    | -- (no sidecar at all)         | --                | exit 0 |
    | sha256("alpha.md").md          | alpha.md          | exit 0, notes=kh:alpha.md |
    | garbage.md                     | alpha.md          | exit 2 unknown_note_sidecar |
    | garbage.md                     | notes/alpha.md    | exit 2 unknown_note_sidecar |
    | sha256("notes/alpha.md").md    | alpha.md          | exit 2 unknown_note_sidecar |
    | sha256("notes/alpha.md").md    | notes/alpha.md    | exit 2 unknown_note_sidecar |
    | sha256("alpha.md").md          | notes/alpha.md    | exit 2 invalid_note_sidecar |

    So the implementation requires the sidecar file name to be
    ``sha256(<notes-root-relative path>)`` *and* the frontmatter ``path:`` to
    carry that same value; the contract asks for ``sha256(<vault-relative
    path>)`` and ``path: notes/alpha.md``.  Those are two different strings
    and therefore two different file names -- the sidecar that §5 describes is
    simply not the sidecar the implementation looks for.

    The implementation resolves the sidecar against the notes root
    (``<vault>/notes/``) and its exported note ref agrees with that
    (``kh:alpha.md``).  A vault note without any sidecar is *not* an error, so
    ``unknown_note_sidecar`` does not mean "the note has no sidecar".

    This test pins the contract and is expected to stay red.
    """
    v = SyntheticVault(tmp_path / "vault-vault-relative")
    v.add_note(ALPHA_NOTE_FILE, heading=ALPHA_HEADING, body=ALPHA_BODY_MARK)
    v.add_sidecar(
        ALPHA_NOTE_FILE,
        tenant="",
        privacy="shared",
        about=(),
        convention=VAULT_RELATIVE_PATH_CONVENTION,
    )
    proc = build(v)
    assert proc.returncode == 0, (
        "按契约 §5 放置旁车（note-meta/<sha256('notes/alpha.md')>.md，"
        "path: notes/alpha.md）时构建失败：\n" + _tail(proc)
    )


def test_the_sidecar_lives_at_the_digest_of_its_path(
    catalog_cli, vault: SyntheticVault
) -> None:
    """Section 5: note-meta/<sha256(path)>.md, the digest of the NFC path."""
    proc = build(vault)
    expect_build_ok(proc)
    expected = vault.root / "note-meta" / f"{sidecar_digest(ALPHA_NOTE_PATH)}.md"
    assert expected.exists(), f"旁车没有放在 note-meta/<sha256(path)>.md：{expected}"
    rows = [
        row
        for row in object_rows(vault.database())
        if ALPHA_NOTE_PATH in str(row.get("ref", ""))
    ]
    assert rows, "旁车没有被读取（笔记对象不存在）"


@pytest.mark.xfail(
    strict=False,
    reason=(
        "本机不可判定：契约 §5（:213-215）要求 path 做 NFC 规范化，但 macOS 的文件系统"
        "会把文件名规范化成 NFD，磁盘上的路径字节和写进去的字节不是一回事，"
        "因此在本地无法干净地区分『实现比较了原始字节』和『实现做了规范化但被文件系统掩盖』；"
        "请在 Linux 上核对（另外：本用例的 sidecar_digest() 辅助函数自己就按契约做了 NFC "
        "规范化，所以它构造的是『文件名为 NFC 摘要、path 字段为 NFD』这一组合）"
    ),
)
def test_the_sidecar_path_is_nfc_normalized(catalog_cli, tmp_path: Path) -> None:
    """Section 5: the path is NFC normalized before the digest is taken."""
    v = SyntheticVault(tmp_path / "vault-nfc")
    rel_path = "cafe\u0301.md"  # the decomposed spelling
    v.add_note(f"notes/{rel_path}", heading="Cafe", body=ALPHA_BODY_MARK)
    # The sidecar declares the decomposed spelling; the contract normalizes it.
    # sidecar_digest() normalizes to NFC on purpose (contract §5), so the file
    # name is the NFC digest while the frontmatter carries the NFD spelling.
    v.add_sidecar(
        rel_path,
        tenant="",
        privacy="shared",
        about=(),
        spelled_path=rel_path,
        digest_path=nfc(rel_path),
    )
    proc = build(v)
    expect_build_ok(proc)


def test_a_sidecar_with_a_wrong_digest_is_a_build_error(catalog_cli, tmp_path: Path) -> None:
    """Section 5: the path must equal the path used for the filename digest."""
    v = SyntheticVault(tmp_path / "vault-baddigest")
    v.add_note(ALPHA_NOTE_FILE, heading=ALPHA_HEADING, body=ALPHA_BODY_MARK)
    v.add_sidecar(
        ALPHA_NOTE_FILE,
        tenant="",
        privacy="shared",
        about=(),
        digest_path="other.md",
    )
    proc = build(v)
    assert proc.returncode != 0, "旁车文件名摘要对不上时构建必须失败"


def test_a_sidecar_for_an_unknown_note_is_a_build_error(catalog_cli, tmp_path: Path) -> None:
    """Section 5: an unknown path is a build error."""
    v = SyntheticVault(tmp_path / "vault-unknownpath")
    v.add_note(ALPHA_NOTE_FILE, heading=ALPHA_HEADING, body=ALPHA_BODY_MARK)
    v.add_sidecar("does-not-exist.md", tenant="", privacy="shared", about=())
    proc = build(v)
    assert proc.returncode != 0, "旁车指向不存在的笔记时构建必须失败"


def test_two_sidecars_claiming_one_note_is_a_build_error(catalog_cli, tmp_path: Path) -> None:
    """Section 5: duplicate ownership is a build error."""
    v = SyntheticVault(tmp_path / "vault-dupowner")
    v.add_note(ALPHA_NOTE_FILE, heading=ALPHA_HEADING, body=ALPHA_BODY_MARK)
    v.add_sidecar(ALPHA_NOTE_FILE, tenant="", privacy="shared", about=())
    other = v.add_sidecar(
        ALPHA_NOTE_FILE,
        tenant="",
        privacy="shared",
        about=(),
        digest_path="alpha.md-duplicate",
    )
    assert other.exists()
    proc = build(v)
    assert proc.returncode != 0, "两个旁车认领同一篇笔记时构建必须失败"


def test_an_invalid_sidecar_privacy_fails_closed(catalog_cli, tmp_path: Path) -> None:
    """Section 5: an invalid or unknown privacy value fails closed."""
    v = SyntheticVault(tmp_path / "vault-badprivacy")
    v.add_note(ALPHA_NOTE_FILE, heading=ALPHA_HEADING, body=ALPHA_BODY_MARK)
    v.add_sidecar(ALPHA_NOTE_FILE, tenant="", privacy="not-a-privacy-class", about=())
    proc = build(v)
    if proc.returncode == 0:
        rows = [
            row
            for row in object_rows(v.database())
            if ALPHA_NOTE_PATH in str(row.get("ref", ""))
        ]
        assert not rows, "非法的隐私值没有 fail closed，笔记仍然进了目录库"


def test_about_must_be_a_list(catalog_cli, tmp_path: Path) -> None:
    """Section 5: about is a list."""
    v = SyntheticVault(tmp_path / "vault-aboutnotlist")
    v.add_note(ALPHA_NOTE_FILE, heading=ALPHA_HEADING, body=ALPHA_BODY_MARK)
    path = v.root / "note-meta" / f"{sidecar_digest(ALPHA_NOTE_PATH)}.md"
    path.write_text(
        "---\n"
        f"path: {ALPHA_NOTE_PATH}\n"
        'tenant: ""\n'
        "privacy: shared\n"
        "about: concept:example\n"
        "---\n",
        encoding="utf-8",
    )
    proc = build(v)
    assert proc.returncode != 0, "about 不是 list 时构建必须失败"


def test_about_items_become_authored_about_links(catalog_cli, vault: SyntheticVault) -> None:
    """Section 5: every about item is an authored about link to the concept."""
    proc = build(vault)
    expect_build_ok(proc)
    matches = [
        row
        for row in link_rows(vault.database())
        if str(row.get("relation")) == "about"
        and str(row.get("dst")) == "concept:example"
        and str(row.get("origin")) == "authored"
    ]
    assert matches, f"没有找到 note→concept 的 authored about 边：{link_rows(vault.database())}"
    assert any(ALPHA_NOTE_PATH in str(row.get("src")) for row in matches), (
        f"about 边的源不是那篇笔记：{[row.get('src') for row in matches]}"
    )
    for row in db_rows(vault.database(), "legacy_ids"):
        assert "concept:example" not in str(row.get("legacy_id")), (
            "about 的概念 oid 进了 legacy_ids"
        )


def test_the_sidecar_body_is_ignored(catalog_cli, vault: SyntheticVault) -> None:
    """Section 5: the body after the frontmatter is sidecar body and ignored."""
    proc = build(vault)
    expect_build_ok(proc)
    blob = vault.database().read_bytes() + export(vault).stdout
    assert SIDECAR_BODY_MARK.encode("ascii") not in blob, "旁车正文被复制进了目录库"


def test_a_candidate_link_is_loaded_as_candidate_origin(
    catalog_cli, vault: SyntheticVault
) -> None:
    """Section 6: candidate rows are loaded with origin=candidate."""
    proc = build(vault)
    expect_build_ok(proc)
    candidates = [
        row
        for row in link_rows(vault.database())
        if str(row.get("origin")) == "candidate"
    ]
    assert candidates, "候选边没有以 candidate 来源进入 links"
    row = candidates[0]
    assert str(row.get("relation")) == "cites"
    assert str(row.get("src")) == "mem:m-alpha"
    assert str(row.get("dst")) == f"kh:{ALPHA_NOTE_PATH}#{ALPHA_HEADING}"
    assert float(row.get("weight")) == 0.5
    assert str(row.get("src_kind")) == "memory", "候选边的 src_kind 不是从规范 ref 派生的"


def test_a_candidate_may_not_inject_an_authored_origin(catalog_cli, tmp_path: Path) -> None:
    """Section 6: origin must be the literal candidate."""
    v = SyntheticVault(tmp_path / "vault-origin")
    v.add_memory("m-alpha", tags=("fleet_path:alpha",))
    v.add_note(ALPHA_NOTE_FILE, heading=ALPHA_HEADING, body=ALPHA_BODY_MARK)
    v.add_sidecar(ALPHA_NOTE_FILE, tenant="", privacy="shared", about=())
    v.add_candidates(
        "batch.jsonl",
        [
            {
                "relation": "cites",
                "src": "mem:m-alpha",
                "dst": f"kh:{ALPHA_NOTE_PATH}#{ALPHA_HEADING}",
                "origin": "authored",
                "weight": 0.5,
                "evidence": {"producer": "acceptance-test"},
            }
        ],
    )
    proc = build(v)
    assert proc.returncode != 0, "候选文件把 origin 写成 authored 时构建必须失败"


@pytest.mark.parametrize("literal", ["NaN", "Infinity", "-Infinity"])
def test_a_candidate_weight_must_be_finite(catalog_cli, tmp_path: Path, literal: str) -> None:
    """Section 6: weight is a finite JSON number."""
    v = SyntheticVault(tmp_path / f"vault-weight-{literal}")
    v.add_memory("m-alpha", tags=("fleet_path:alpha",))
    v.add_note(ALPHA_NOTE_FILE, heading=ALPHA_HEADING, body=ALPHA_BODY_MARK)
    v.add_sidecar(ALPHA_NOTE_FILE, tenant="", privacy="shared", about=())
    v.add_candidates(
        "batch.jsonl",
        [
            '{"relation":"cites","src":"mem:m-alpha",'
            f'"dst":"kh:{ALPHA_NOTE_PATH}#{ALPHA_HEADING}","origin":"candidate",'
            f'"weight":{literal},"evidence":{{"producer":"acceptance-test"}}}}' 
        ],
    )
    proc = build(v)
    assert proc.returncode != 0, f"weight={literal} 时构建必须失败"


@pytest.mark.parametrize("bad_field", ["body", "excerpt", "text"])
def test_candidate_evidence_may_not_carry_a_body(
    catalog_cli, tmp_path: Path, bad_field: str
) -> None:
    """Section 6: evidence carries provenance metadata and no body/excerpt field."""
    v = SyntheticVault(tmp_path / f"vault-evidence-{bad_field}")
    v.add_memory("m-alpha", tags=("fleet_path:alpha",))
    v.add_note(ALPHA_NOTE_FILE, heading=ALPHA_HEADING, body=ALPHA_BODY_MARK)
    v.add_sidecar(ALPHA_NOTE_FILE, tenant="", privacy="shared", about=())
    v.add_candidates(
        "batch.jsonl",
        [
            {
                "relation": "cites",
                "src": "mem:m-alpha",
                "dst": f"kh:{ALPHA_NOTE_PATH}#{ALPHA_HEADING}",
                "origin": "candidate",
                "weight": 0.5,
                "evidence": {"producer": "acceptance-test", bad_field: ALPHA_BODY_MARK},
            }
        ],
    )
    proc = build(v)
    assert proc.returncode != 0, f"evidence 里带 {bad_field} 时构建必须失败"


def test_candidate_optional_fields_default_to_null(catalog_cli, vault: SyntheticVault) -> None:
    """Section 6: valid_from, valid_to and epistemic_max are optional and null."""
    proc = build(vault)
    expect_build_ok(proc)
    candidates = [
        row
        for row in link_rows(vault.database())
        if str(row.get("origin")) == "candidate"
    ]
    assert candidates
    for row in candidates:
        for key in ("valid_from", "valid_to", "epistemic_max"):
            assert key in row, f"候选边缺少 {key} 列"
            assert row[key] is None, f"候选边的 {key} 不是 null：{row[key]!r}"


def test_candidate_endpoint_kinds_are_derived_not_taken_from_the_sidecar(
    catalog_cli, tmp_path: Path
) -> None:
    """Section 6: src_kind and dst_kind are derived from the canonical refs."""
    v = SyntheticVault(tmp_path / "vault-srckind")
    v.add_memory("m-alpha", tags=("fleet_path:alpha",))
    v.add_note(ALPHA_NOTE_FILE, heading=ALPHA_HEADING, body=ALPHA_BODY_MARK)
    v.add_sidecar(ALPHA_NOTE_FILE, tenant="", privacy="shared", about=())
    v.add_candidates(
        "batch.jsonl",
        [
            {
                "relation": "cites",
                "src": "mem:m-alpha",
                "dst": f"kh:{ALPHA_NOTE_PATH}#{ALPHA_HEADING}",
                "origin": "candidate",
                "weight": 0.5,
                "evidence": {"producer": "acceptance-test"},
                "src_kind": "note",
                "dst_kind": "memory",
            }
        ],
    )
    proc = build(v)
    if proc.returncode != 0:
        pytest.skip(
            "实现把已知的 src_kind/dst_kind 覆盖当成了未知字段并拒绝构建"
            "（契约 §6 两句话可以有两种读法，见报告）"
        )
    candidates = [row for row in link_rows(v.database()) if str(row.get("origin")) == "candidate"]
    assert candidates, "候选边没有进入 links"
    for row in candidates:
        assert str(row.get("src_kind")) != "note", "src_kind 采信了候选文件里的覆盖值"
        assert str(row.get("dst_kind")) != "memory", "dst_kind 采信了候选文件里的覆盖值"


def test_unknown_candidate_fields_are_rejected(catalog_cli, tmp_path: Path) -> None:
    """Section 6: unknown fields are rejected rather than silently persisted."""
    v = SyntheticVault(tmp_path / "vault-unknownfield")
    v.add_memory("m-alpha", tags=("fleet_path:alpha",))
    v.add_note(ALPHA_NOTE_FILE, heading=ALPHA_HEADING, body=ALPHA_BODY_MARK)
    v.add_sidecar(ALPHA_NOTE_FILE, tenant="", privacy="shared", about=())
    v.add_candidates(
        "batch.jsonl",
        [
            {
                "relation": "cites",
                "src": "mem:m-alpha",
                "dst": f"kh:{ALPHA_NOTE_PATH}#{ALPHA_HEADING}",
                "origin": "candidate",
                "weight": 0.5,
                "evidence": {"producer": "acceptance-test"},
                "surprise": "value",
            }
        ],
    )
    proc = build(v)
    assert proc.returncode != 0, "候选里有未知字段时构建必须失败"


@pytest.mark.parametrize(
    ("name", "line"),
    [
        ("malformed-json", "{not json"),
        ("non-object-line", '"just a string"'),
        ("invalid-endpoint", None),
        ("unknown-relation", None),
        ("duplicate-conflicting", None),
    ],
)
def test_a_malformed_candidate_fails_the_build(
    catalog_cli, tmp_path: Path, name: str, line: str | None
) -> None:
    """Section 6: malformed input fails the build."""
    v = SyntheticVault(tmp_path / f"vault-badcand-{name}")
    v.add_memory("m-alpha", tags=("fleet_path:alpha",))
    v.add_note(ALPHA_NOTE_FILE, heading=ALPHA_HEADING, body=ALPHA_BODY_MARK)
    v.add_sidecar(ALPHA_NOTE_FILE, tenant="", privacy="shared", about=())
    base = {
        "relation": "cites",
        "src": "mem:m-alpha",
        "dst": f"kh:{ALPHA_NOTE_PATH}#{ALPHA_HEADING}",
        "origin": "candidate",
        "weight": 0.5,
        "evidence": {"producer": "acceptance-test"},
    }
    if name == "invalid-endpoint":
        row = dict(base, dst=f"kh:{ALPHA_NOTE_PATH}#Nope", src="mem:bad ref")
    elif name == "unknown-relation":
        row = dict(base, relation="no-such-relation")
    elif name == "duplicate-conflicting":
        row = base
        v.add_candidates("a.jsonl", [row])
        v.add_candidates("b.jsonl", [dict(base, weight=0.75)])
        proc = build(v)
        assert proc.returncode != 0, "重复冲突的候选必须让构建失败"
        return
    else:
        row = line
    v.add_candidates("batch.jsonl", [row if isinstance(row, str) else row])
    proc = build(v)
    assert proc.returncode != 0, f"{name} 形式的候选必须让构建失败"


def test_loading_candidates_never_approves_them(catalog_cli, tmp_path: Path) -> None:
    """Sections 6 and 8: loading a candidate never writes an object field."""
    plain = SyntheticVault(tmp_path / "vault-nocand")
    plain.add_memory("m-alpha", tags=("fleet_path:alpha",))
    plain.add_note(ALPHA_NOTE_FILE, heading=ALPHA_HEADING, body=ALPHA_BODY_MARK)
    plain.add_sidecar(ALPHA_NOTE_FILE, tenant="", privacy="shared", about=())
    expect_build_ok(build(plain))

    with_cand = SyntheticVault(tmp_path / "vault-cand")
    with_cand.add_memory("m-alpha", tags=("fleet_path:alpha",))
    with_cand.add_note(ALPHA_NOTE_FILE, heading=ALPHA_HEADING, body=ALPHA_BODY_MARK)
    with_cand.add_sidecar(ALPHA_NOTE_FILE, tenant="", privacy="shared", about=())
    with_cand.add_candidates(
        "batch.jsonl",
        [
            {
                "relation": "cites",
                "src": "mem:m-alpha",
                "dst": f"kh:{ALPHA_NOTE_PATH}#{ALPHA_HEADING}",
                "origin": "candidate",
                "weight": 0.5,
                "evidence": {"producer": "acceptance-test"},
            }
        ],
    )
    expect_build_ok(build(with_cand))

    # source_mtime is internal bookkeeping that the contract excludes from the
    # export; the two vaults are written at different instants, so it is not
    # comparable here.
    volatile = {"authority_head", "generation", "built_at", "source_mtime"}
    before = {
        str(row.get("ref")): {k: v for k, v in row.items() if k not in volatile}
        for row in object_rows(plain.database())
    }
    after = {
        str(row.get("ref")): {k: v for k, v in row.items() if k not in volatile}
        for row in object_rows(with_cand.database())
    }
    assert before == after, "候选文件改变了对象行（候选被批准了？）"
    assert any(
        str(row.get("origin")) == "candidate" for row in link_rows(with_cand.database())
    ), "候选边没有以 candidate 进入 links"


# ===========================================================================
# E. atomic replacement and failure safety  (section 7)
# ===========================================================================


def _leftovers(vault: SyntheticVault) -> list[str]:
    """Files a build left behind that are neither L0 inputs nor the catalogue.

    The builder's own lock file (``catalog.sqlite3.lock``) is not a temporary
    database: §7 step 1 asks for a single-builder lock, and the contract does
    not say the lock file has to be removed again.
    """
    ignored = {"catalog.sqlite3", "vault.yaml", "catalog.sqlite3.lock"}
    return [
        name
        for name in vault.relative_files()
        if name not in ignored
        and not name.startswith(".")
        and not name.startswith("memories/")
        and not name.startswith("notes/")
        and not name.startswith("note-meta/")
        and not name.startswith("_candidates/")
    ]


def test_a_successful_build_leaves_no_temporary_files(catalog_cli, vault: SyntheticVault) -> None:
    """Sections 7: the temporary database is removed, no wal/shm is required."""
    proc = build(vault)
    expect_build_ok(proc)
    assert _leftovers(vault) == [], f"构建后目录里留下了多余的文件：{_leftovers(vault)}"
    for suffix in ("-wal", "-shm"):
        assert not (vault.root / f"catalog.sqlite3{suffix}").exists(), (
            f"提交后的目录库还带着 {suffix} 边车文件"
        )


def test_a_successful_build_leaves_a_complete_catalogue(
    catalog_cli, vault: SyntheticVault
) -> None:
    """Sections 7: the commit point installs a complete catalogue."""
    proc = build(vault)
    expect_build_ok(proc)
    tables = db_tables(vault.database())
    for name in REQUIRED_TABLES:
        assert name in tables
    document = export_document(vault)
    assert document["objects"], "提交后的目录库里没有任何对象"
    assert document["format"] == EXPORT_FORMAT


def _failure_modes() -> list[tuple[str, Any]]:
    """The failure kinds the contract says must preserve the old catalogue."""
    return [
        ("malformed-candidate", lambda v: v.add_candidates("bad.jsonl", ["{not json"])),
        ("unknown-relation", lambda v: v.add_candidates(
            "bad.jsonl",
            [
                {
                    "relation": "no-such-relation",
                    "src": "mem:m-alpha",
                    "dst": f"kh:{ALPHA_NOTE_PATH}#{ALPHA_HEADING}",
                    "origin": "candidate",
                    "weight": 0.5,
                    "evidence": {"producer": "acceptance-test"},
                }
            ],
        )),
        ("bad-sidecar-digest", lambda v: v.add_sidecar(
            ALPHA_NOTE_PATH, tenant="", privacy="shared", about=(), digest_path="other.md"
        )),
        ("bad-privacy", lambda v: v.add_sidecar(
            ALPHA_NOTE_PATH, tenant="", privacy="not-a-class", about=()
        )),
        ("legacy-conflict", lambda v: v.add_memory("m-gamma", tags=("fleet_path:alpha",))),
    ]


@pytest.mark.parametrize("mode", [name for name, _ in _failure_modes()])
def test_a_failed_build_keeps_the_old_catalogue_byte_for_byte(
    catalog_cli, tmp_path: Path, mode: str
) -> None:
    """Section 7: any failure before the commit point leaves the old catalogue."""
    v = SyntheticVault(tmp_path / f"vault-fail-{mode}")
    v.add_memory("m-alpha", tags=("fleet_path:alpha",))
    v.add_note(ALPHA_NOTE_FILE, heading=ALPHA_HEADING, body=ALPHA_BODY_MARK)
    v.add_sidecar(ALPHA_NOTE_FILE, tenant="", privacy="shared", about=())
    expect_build_ok(build(v))
    before = v.database().read_bytes()
    before_export = export(v).stdout

    for name, mutate in _failure_modes():
        if name == mode:
            mutate(v)
    proc = build(v)
    assert proc.returncode != 0, f"{mode} 失败时构建必须返回非 0"
    assert v.database().read_bytes() == before, f"{mode} 之后旧目录库被改动了"
    assert export(v).stdout == before_export, f"{mode} 之后旧目录库不再是原来那份"


@pytest.mark.parametrize("mode", [name for name, _ in _failure_modes()])
def test_a_failed_build_leaves_no_partial_catalogue(
    catalog_cli, tmp_path: Path, mode: str
) -> None:
    """Section 7: a crashed or cancelled build cannot expose a partial catalogue."""
    v = SyntheticVault(tmp_path / f"vault-partial-{mode}")
    v.add_memory("m-alpha", tags=("fleet_path:alpha",))
    v.add_note(ALPHA_NOTE_FILE, heading=ALPHA_HEADING, body=ALPHA_BODY_MARK)
    v.add_sidecar(ALPHA_NOTE_FILE, tenant="", privacy="shared", about=())
    for name, mutate in _failure_modes():
        if name == mode:
            mutate(v)
    proc = build(v)
    assert proc.returncode != 0
    if v.database().exists():
        assert not _leftovers(v), f"失败的构建留下了半成品：{_leftovers(v)}"


def test_two_concurrent_builds_do_not_corrupt_the_catalogue(
    catalog_cli, vault: SyntheticVault
) -> None:
    """Section 7: a second builder cannot race the lock."""
    env = dict(os.environ)
    first = subprocess.Popen(
        [sys.executable, "-c", _CLI_BOOTSTRAP, "catalog", "build", "--vault", str(vault.root)],
        cwd=str(vault.root),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    second = subprocess.Popen(
        [sys.executable, "-c", _CLI_BOOTSTRAP, "catalog", "build", "--vault", str(vault.root)],
        cwd=str(vault.root),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    first.communicate()
    second.communicate()
    assert vault.database().exists(), "并发构建之后目录库不见了"
    tables = db_tables(vault.database())
    for name in REQUIRED_TABLES:
        assert name in tables, f"并发构建之后的目录库不完整：缺 {name}"
    document = export_document(vault)
    assert document["format"] == EXPORT_FORMAT


# ===========================================================================
# F. CLI and shadow mode  (section 9)
# ===========================================================================


def test_the_cli_exposes_build_status_and_export(catalog_cli) -> None:
    """Section 9: the three PANEL_OPS commands."""
    proc = run_cli(["catalog", "--help"])
    assert proc.returncode == 0
    text = _as_text(proc.stdout) + _as_text(proc.stderr)
    for command in ("build", "status", "export"):
        assert command in text, f"`memfw catalog --help` 里没有 {command}"


def test_the_default_database_is_the_vault_catalogue(catalog_cli, vault: SyntheticVault) -> None:
    """Section 9: the default database is the vault's catalog.sqlite3."""
    proc = build(vault)
    expect_build_ok(proc)
    assert vault.database().exists(), "默认没有建在 <vault>/catalog.sqlite3"


def test_status_does_not_build_or_repair(catalog_cli, vault: SyntheticVault) -> None:
    """Section 9: status opens the catalogue read-only and repairs nothing."""
    status(vault)
    assert not vault.database().exists(), "status 在没有目录库时创建了一个"
    expect_build_ok(build(vault))
    before = vault.database().read_bytes()
    stat = status(vault)
    assert stat.returncode == 0, _tail(stat)
    assert vault.database().read_bytes() == before, "status 改动了目录库"


def test_status_reports_the_head_and_the_counts(catalog_cli, vault: SyntheticVault) -> None:
    """Section 9: status reports the head and the deterministic counts."""
    expect_build_ok(build(vault))
    document = export_document(vault)
    stat = status(vault)
    assert stat.returncode == 0, _tail(stat)
    text = _as_text(stat.stdout) + _as_text(stat.stderr)
    assert str(document["authority_head"]) in text, "status 没有报告 authority head"
    assert str(len(document["objects"])) in text, "status 没有报告对象计数"
    assert str(len(document["links"])) in text, "status 没有报告边计数"


def test_export_writes_only_canonical_json_and_does_not_touch_the_database(
    catalog_cli, vault: SyntheticVault
) -> None:
    """Section 9: export writes canonical JSON to stdout only."""
    expect_build_ok(build(vault))
    before = vault.database().read_bytes()
    proc = export(vault)
    assert proc.returncode == 0, _tail(proc)
    document = json.loads(proc.stdout.decode("utf-8"))
    assert proc.stdout == canonical_json(document)
    assert vault.database().read_bytes() == before, "export 改动了目录库"


def test_the_three_commands_have_no_implicit_projection_side_effects(
    catalog_cli, vault: SyntheticVault
) -> None:
    """Section 9: all three commands are shadow-only by default."""
    expect_build_ok(build(vault))
    baseline = set(vault.relative_files())
    status(vault)
    export(vault)
    after = set(vault.relative_files())
    assert after == baseline, f"status/export 产生了额外文件：{sorted(after - baseline)}"


def test_a_failed_build_exits_nonzero_with_a_machine_readable_error(
    catalog_cli, tmp_path: Path
) -> None:
    """Section 9: build failures exit nonzero and emit the fixed error."""
    v = _conflicting_vault(tmp_path, "vault-clierror")
    proc = build(v)
    assert proc.returncode != 0, "冲突构建必须返回非 0"
    payload = _json_payload(proc)
    assert payload.get("code") == LEGACY_CONFLICT_CODE, (
        f"错误码不是 {LEGACY_CONFLICT_CODE}：{payload}"
    )


def test_cli_output_never_contains_l0_body_text(catalog_cli, vault: SyntheticVault) -> None:
    """Sections 1 and 9: normal CLI output and logs contain metadata only."""
    procs = [build(vault), status(vault), export(vault)]
    for proc in procs:
        text = _as_text(proc.stdout) + _as_text(proc.stderr)
        for marker in (ALPHA_BODY_MARK, BETA_BODY_MARK, MEMORY_BODY_MARK, SIDECAR_BODY_MARK):
            assert marker not in text, f"CLI 输出里出现了 L0 正文 {marker}"


# ===========================================================================
# G. authority head  (section 4)
# ===========================================================================


def _spy_entries(call: dict[str, Any]) -> list[tuple[str, Any]]:
    """The ``files`` argument as it was handed to the contract function.

    ``authority_content_head(files, meta_items_sha256)`` takes a sequence of
    ``(id, bytes)`` pairs, so the recorded entries are handed back in that
    shape; byte payloads are stored as ``bytes:<hex>`` and turned back into
    bytes here.
    """
    entries: list[tuple[str, Any]] = []
    for key, value in call.get("files") or []:
        if isinstance(value, str) and value.startswith("bytes:"):
            value = bytes.fromhex(value[len("bytes:"):])
        entries.append((str(key), value))
    return entries


def test_the_head_is_computed_by_the_contract_function(
    catalog_cli, vault, tmp_path, contract_package
) -> None:
    """Section 4: the head comes from memfw_catalog_contract.authority_content_head."""
    proc, calls = build_with_spy(vault, tmp_path / "spy")
    expect_build_ok(proc)
    head_calls = [c for c in calls if c.get("kind") == "authority_content_head"]
    assert head_calls, "构建过程中没有调用 authority_content_head（head 是自己重写的？）"
    stored = str(export_document(vault)["authority_head"])
    for call in head_calls:
        assert str(call.get("result")) == stored, (
            "存下来的 head 不是契约函数返回的值（被加了前缀/盐/改动过？）"
        )
        assert contract_package.authority_content_head(
            _spy_entries(call), call.get("meta")
        ) == stored, "存下来的 head 不等于契约算法对同一组输入的结果"


def test_the_head_covers_the_rebuildable_l0_snapshot(catalog_cli, vault, tmp_path) -> None:
    """Section 4: the files argument covers the rebuildable L0 snapshot."""
    proc, calls = build_with_spy(vault, tmp_path / "spy")
    expect_build_ok(proc)
    head_calls = [c for c in calls if c.get("kind") == "authority_content_head"]
    assert head_calls, "构建过程中没有调用 authority_content_head"
    files = dict(_spy_entries(head_calls[-1]))
    assert files, "head 的 files 参数是空的"
    # §4 says the ids are "stable vault-relative ids"; the implementation uses
    # the canonical object ref for the objects and the vault-relative path for
    # the sidecars and the candidate files.  Both spellings are accepted here,
    # the payload has to be the exact bytes in either case.
    expected_ids = {
        "memories/m-alpha.md": ("memories/m-alpha.md", "mem:m-alpha"),
        ALPHA_NOTE_FILE: (ALPHA_NOTE_FILE, f"kh:{ALPHA_NOTE_PATH}"),
        f"note-meta/{sidecar_digest(ALPHA_NOTE_PATH)}.md": (
            f"note-meta/{sidecar_digest(ALPHA_NOTE_PATH)}.md",
        ),
        "_candidates/links/batch.jsonl": ("_candidates/links/batch.jsonl",),
    }
    for relative, ids in expected_ids.items():
        matches = [key for key in files if key in ids]
        assert matches, f"head 没有覆盖 {relative}；files={sorted(files)}"
        for key in matches:
            assert not str(key).startswith("/"), f"head 的文件 id 不是 vault 相对路径：{key}"
            assert files[key] == (vault.root / relative).read_bytes(), (
                f"{relative} 在 head 里的不是精确字节"
            )


def test_the_head_excludes_conversation_stores(catalog_cli, vault, tmp_path) -> None:
    """Section 4: conversation stores are excluded from the head."""
    (vault.root / "conversations.sqlite").write_bytes(b"")
    proc, calls = build_with_spy(vault, tmp_path / "spy")
    expect_build_ok(proc)
    head_calls = [c for c in calls if c.get("kind") == "authority_content_head"]
    assert head_calls, "构建过程中没有调用 authority_content_head"
    files = head_calls[-1].get("files") or {}
    for key in files:
        assert "conversation" not in str(key).lower(), f"会话库进了 head：{key}"


def test_all_rows_of_one_generation_record_the_same_head(
    catalog_cli, vault: SyntheticVault
) -> None:
    """Section 4: one build generation records an identical head everywhere."""
    proc = build(vault)
    expect_build_ok(proc)
    document = export_document(vault)
    head = str(document["authority_head"])
    for projection in document.get("projections", []):
        assert str(projection.get("authority_head")) == head, "投影登记的 head 与库级 head 不一致"
    for table in ("objects", "links", "legacy_ids", "tombstones"):
        for row in db_rows(vault.database(), table):
            if "authority_head" in row:
                assert str(row["authority_head"]) == head, f"{table} 里记录的 head 不一致"


def test_changing_a_sidecar_changes_the_head(catalog_cli, vault: SyntheticVault) -> None:
    """Section 4: a changed sidecar changes the head even without a body change."""
    proc = build(vault)
    expect_build_ok(proc)
    first = str(export_document(vault)["authority_head"])
    sidecar = vault.root / "note-meta" / f"{sidecar_digest(ALPHA_NOTE_PATH)}.md"
    sidecar.write_text(
        sidecar.read_text(encoding="utf-8").replace("privacy: shared", "privacy: local-private"),
        encoding="utf-8",
    )
    proc = build(vault)
    expect_build_ok(proc)
    second = str(export_document(vault)["authority_head"])
    assert first != second, "改了旁车之后 head 没有变"


@pytest.mark.skip(reason="黑盒无法在构建的中途改动源文件，契约也没有规定注入点")
def test_a_hash_mismatch_before_replacement_fails_the_build(
    catalog_cli, vault: SyntheticVault
) -> None:
    """Section 4: any hash mismatch discovered before replacement fails the build."""
    raise AssertionError("unreachable")

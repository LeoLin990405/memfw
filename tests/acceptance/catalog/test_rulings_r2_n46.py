"""070-N46: a blank sidecar privacy fails the build; whitespace-only privacy is ``unknown``.

Item: 070-N46 (Leo 2026-11-25), ruling background in
``<inbox>/rulings-070-080-20261125.md`` lines 798-816.

Contracts (inbox versions are authoritative):

* ``<inbox>/contracts/catalog-store-v1.md`` §5 -- the
  ``note-meta/<sha256(path)>.md`` sidecar: ``path`` relative to the notes root
  (070-N03), ``tenant`` canonical ``""`` (070-N47), and "privacy is required
  ... invalid/unknown values fail closed. Absent, null, empty or
  whitespace-only privacy is a missing required field and fails the build; the
  catalog-v1 §4 'empty -> public' mapping does not apply to a confirmed
  sidecar".  §7: any error before ``os.replace`` leaves the previous
  ``catalog.sqlite3`` "available and unchanged"; §9: build failures exit
  nonzero.
* ``<inbox>/contracts/catalog-v1.md`` §4 table: "anything
  else, including a whitespace-only value -> unknown"; "'Empty' means the
  zero-length string ... This does not change C1 (§6.4): absent, null or empty
  ObjectRecord privacy is still public."  §3: a builder keeps the previous
  projection on any failed build.

Independence: written by the acceptance-test side from the contracts only.  No
implementation source under ``src/`` or ``packages/*/src`` was read; only
public names and ``inspect.signature`` of ``normalize_privacy``, ``admit`` and
``ObjectRecord``.  Every vault and note is synthetic under ``tmp_path``; child
processes get HOME/XDG inside ``tmp_path`` and no proxy variables, so no real
vault or ``~/.local/share/memfw`` is touched.  Product imports happen inside
the tests, so a missing feature is a *failed* test, never a collection error.
"""

from __future__ import annotations

import hashlib
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

# ---------------------------------------------------------------------------
# helpers (copied/adapted from test_catalog_gaps_mx15.py / test_catalog_store.py)
# ---------------------------------------------------------------------------

MISSING = object()

_CLI = "import sys; from memfw.cli import app; sys.exit(app())"

VAULT_YAML = (
    "schema_version: 1\ncontent_format: markdown-frontmatter\ndefault_layer: current\n"
    "default_tier: hot\npermissions: propose_then_confirm\nhistory_keep: 2\n"
    "archive_keep_history: 1\nlog_keep_recent: 100\nbudget_level: 10MB\nbudget_mode: body\n"
    "budget_scope: hot\nanchor_always_hot: true\nkeyness_enabled: false\nkeyness_window: 20\n"
    "keyness_top_k: 5\nknowledge_protection_boost: 1.0\nauto_enforce_on_write: false\n"
)

#: Note file ``<vault>/notes/alpha.md``; per 070-N03 the sidecar path is
#: relative to the notes root, so it is ``alpha.md`` and the ref is ``kh:alpha.md``.
NOTE_PATH = "alpha.md"
NOTE_REF = f"kh:{NOTE_PATH}"
BODY_MARK = "N46BODYMARK9Z"

#: Raw YAML for the ``privacy`` line.  ``None`` drops the line entirely.
BLANK_PRIVACY = [
    pytest.param(None, id="key-missing"),
    pytest.param("privacy: null", id="null"),
    pytest.param("privacy: ~", id="tilde"),
    pytest.param('privacy: ""', id="empty"),
    pytest.param('privacy: " "', id="space"),
    pytest.param('privacy: "\\t"', id="tab"),
    pytest.param("privacy:", id="yaml-no-value"),
]
NON_STRING_PRIVACY = [
    pytest.param("privacy: 1", id="int"),
    pytest.param("privacy: [local-private]", id="list"),
    pytest.param("privacy: {a: b}", id="mapping"),
    pytest.param("privacy: true", id="bool"),
]
VALID_PRIVACY = [
    pytest.param("local-private", "local-private", id="local-private"),
    pytest.param("public", "public", id="public-explicit"),
    pytest.param("shared", "shared", id="shared"),
    pytest.param("fleet", "shared", id="fleet-legacy"),
]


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
        pytest.fail(
            f"`memfw catalog build` 不可用（本 ref 未实现 catalog-store-v1）：\n{tail(proc)}"
        )


def contract() -> Any:
    try:
        import memfw_catalog_contract
    except ModuleNotFoundError as exc:
        pytest.fail(f"memfw_catalog_contract 不可导入（catalog-v1 未实现）：{exc}")
    return memfw_catalog_contract


def sidecar_file(root: Path) -> Path:
    digest = hashlib.sha256(NOTE_PATH.encode("utf-8")).hexdigest()
    return root / "note-meta" / f"{digest}.md"


def write_sidecar(root: Path, privacy_line: str | None) -> None:
    lines = [f"path: {NOTE_PATH}", 'tenant: ""']
    if privacy_line is not None:
        lines.append(privacy_line)
    lines.append("about: []")
    text = "---\n" + "\n".join(lines) + f"\n---\n\n{BODY_MARK} sidecar body\n"
    sidecar_file(root).write_text(text, encoding="utf-8")


def make_vault(root: Path, privacy_line: str | None) -> Path:
    for name in ("memories", "notes", "note-meta", "_candidates/links"):
        (root / name).mkdir(parents=True, exist_ok=True)
    (root / "vault.yaml").write_text(VAULT_YAML, encoding="utf-8")
    (root / "notes" / NOTE_PATH).write_text(f"# Alpha\n\n{BODY_MARK} note body\n", encoding="utf-8")
    write_sidecar(root, privacy_line)
    return root


def build(tmp_path: Path, root: Path) -> subprocess.CompletedProcess:
    return run_cli(tmp_path, "catalog", "build", "--vault", str(root))


def db_path(root: Path) -> Path:
    return root / "catalog.sqlite3"


def rows(root: Path, table: str) -> list[dict[str, Any]]:
    con = sqlite3.connect(db_path(root).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        cols = [r[1] for r in con.execute(f"PRAGMA table_info({table})")]
        return [dict(zip(cols, row, strict=False)) for row in con.execute(f"SELECT * FROM {table}")]
    finally:
        con.close()


def note_rows(root: Path) -> list[dict[str, Any]]:
    return [r for r in rows(root, "objects") if r.get("ref") == NOTE_REF]


def snapshot(root: Path) -> tuple[bytes, list, list]:
    return (db_path(root).read_bytes(), rows(root, "objects"), rows(root, "projections"))


def assert_no_body_leak(proc: subprocess.CompletedProcess, what: str) -> None:
    assert BODY_MARK not in proc.stdout + proc.stderr, f"{what}：错误输出带出了正文\n{tail(proc)}"


# ===========================================================================
# A. catalog-store-v1 §5: sidecar privacy at build time
# ===========================================================================


@pytest.mark.parametrize("privacy_line", BLANK_PRIVACY)
def test_a_blank_sidecar_privacy_fails_a_fresh_build(
    tmp_path: Path, privacy_line: str | None
) -> None:
    """§5 (070-N46): absent/null/empty/whitespace-only privacy fails the build; no catalogue \
appears."""
    require_catalog_cli(tmp_path)
    root = make_vault(tmp_path / "v", privacy_line)
    proc = build(tmp_path, root)
    stored = note_rows(root) if db_path(root).exists() else "<无 catalog.sqlite3>"
    assert proc.returncode != 0, (
        f"privacy 行 {privacy_line!r}：构建应失败（缺必填字段），却成功；"
        f"笔记行 {stored}\n{tail(proc)}"
    )
    assert not db_path(root).exists(), (
        f"privacy 行 {privacy_line!r}：失败的构建留下了 catalog.sqlite3"
    )
    assert_no_body_leak(proc, f"privacy 行 {privacy_line!r}")


@pytest.mark.parametrize("privacy_line", BLANK_PRIVACY)
def test_a_blank_sidecar_privacy_keeps_the_previous_catalogue(
    tmp_path: Path, privacy_line: str | None
) -> None:
    """§5 + §7 + catalog-v1 §3: after a good build, a blank-privacy rebuild fails and changes \
nothing."""
    require_catalog_cli(tmp_path)
    root = make_vault(tmp_path / "v", "privacy: local-private")
    first = build(tmp_path, root)
    assert first.returncode == 0, f"对照首次构建（privacy: local-private）应成功\n{tail(first)}"
    before = snapshot(root)

    write_sidecar(root, privacy_line)
    proc = build(tmp_path, root)
    after = snapshot(root) if db_path(root).exists() else None
    assert proc.returncode != 0, (
        f"privacy 行 {privacy_line!r}：重建应失败，却成功；笔记行 "
        f"{note_rows(root) if db_path(root).exists() else '<无>'}\n{tail(proc)}"
    )
    assert after is not None, "失败的重建删掉了旧 catalog.sqlite3"
    assert after[0] == before[0], (
        f"privacy 行 {privacy_line!r}：失败的重建改了旧目录库字节；"
        f"objects 前 {before[1]} 后 {after[1]}"
    )
    assert after[1:] == before[1:], f"objects/projections 行变化：前 {before[1:]} 后 {after[1:]}"
    assert_no_body_leak(proc, f"privacy 行 {privacy_line!r}")


def _assert_fail_closed(tmp_path: Path, root: Path, what: str) -> None:
    """"invalid/unknown values fail closed": build fails, or the note is never \
stored above ``unknown``.

    〔判断〕§5 says "fail closed" for invalid/unknown values but "fails the build"
    only for the blank group, so both a failed build and a stored ``unknown``
    (or an absent note row) satisfy the contract.  A stored ``public``/``shared``/
    ``local-private`` does not.
    """
    proc = build(tmp_path, root)
    assert_no_body_leak(proc, what)
    if proc.returncode != 0:
        return
    got = note_rows(root)
    classes = [r.get("privacy") for r in got]
    assert all(c == "unknown" for c in classes), (
        f"{what}：构建成功且笔记 privacy 存为 {classes!r} "
        f"（应失败或 fail closed 为 unknown）\n{tail(proc)}"
    )


@pytest.mark.parametrize("privacy_line", NON_STRING_PRIVACY)
def test_a_non_string_sidecar_privacy_fails_closed(tmp_path: Path, privacy_line: str) -> None:
    """§5: a non-string privacy is invalid and fails closed."""
    require_catalog_cli(tmp_path)
    root = make_vault(tmp_path / "v", privacy_line)
    _assert_fail_closed(tmp_path, root, f"privacy 行 {privacy_line!r}")


def test_an_unknown_sidecar_privacy_fails_closed(tmp_path: Path) -> None:
    """§5: an unknown value (``secret``) fails closed (existing semantics, control)."""
    require_catalog_cli(tmp_path)
    root = make_vault(tmp_path / "v", "privacy: secret")
    _assert_fail_closed(tmp_path, root, "privacy: secret")


@pytest.mark.parametrize(("value", "expected"), VALID_PRIVACY)
def test_a_valid_sidecar_privacy_builds_with_that_class(
    tmp_path: Path, value: str, expected: str
) -> None:
    """§5 control: a canonical class or accepted legacy spelling builds; explicit ``public`` is \
allowed."""
    require_catalog_cli(tmp_path)
    root = make_vault(tmp_path / "v", f"privacy: {value}")
    proc = build(tmp_path, root)
    assert proc.returncode == 0, f"privacy: {value} 应构建成功\n{tail(proc)}"
    got = note_rows(root)
    assert got, f"目录库里没有 {NOTE_REF}：{[r.get('ref') for r in rows(root, 'objects')]}"
    classes = [r.get("privacy") for r in got]
    assert classes == [expected] * len(got), f"privacy: {value} 存为 {classes!r}，期望 {expected!r}"
    tenants = [r.get("tenant") for r in got]
    assert tenants == [""] * len(got), f"tenant 应为规范值 ''（N47），实际 {tenants!r}"


# ===========================================================================
# B. catalog-v1 §4: the mapping layer
# ===========================================================================


@pytest.mark.parametrize(
    "raw", [" ", "\t", "\n", "  "], ids=["space", "tab", "newline", "two-spaces"]
)
def test_normalize_privacy_maps_whitespace_only_to_unknown(raw: str) -> None:
    """catalog-v1 §4: "anything else, including a whitespace-only value -> unknown"."""
    cat = contract()
    got = cat.normalize_privacy(raw)
    assert got == "unknown", f"normalize_privacy({raw!r}) = {got!r}，期望 'unknown'"


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        pytest.param("", "public", id="empty"),
        pytest.param(None, "public", id="none"),
        pytest.param("public", "public", id="public"),
        pytest.param("none", "public", id="str-none"),
        pytest.param("null", "public", id="str-null"),
        pytest.param("fleet", "shared", id="fleet"),
        pytest.param("shared", "shared", id="shared"),
        pytest.param("local-private", "local-private", id="local-private"),
    ],
)
def test_normalize_privacy_control_values(raw: Any, expected: str) -> None:
    """catalog-v1 §4 control: the zero-length string and absent still map to public (C1 \
unchanged)."""
    cat = contract()
    got = cat.normalize_privacy(raw)
    assert got == expected, f"normalize_privacy({raw!r}) = {got!r}，期望 {expected!r}"


STRICT = {"name": "strict"}
RESOLVE = {"name": "projection", "stage": "resolve"}
BUILD_OFF_HOST = {"name": "projection", "stage": "build", "off_host": True}
PRIVACY_PROFILES = {"strict": STRICT, "resolve": RESOLVE, "build+off_host": BUILD_OFF_HOST}


def _record(privacy: Any) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "ref": "mem:alpha",
        "kind": "memory",
        "tenant": "",
        "source": "",
        "status": "unconfirmed",
        "lifecycle": "active",
        "tier": "hot",
        "is_stub": False,
        "layer": "current",
        "lifecycle_join": "ok",
        "join_status": "ok",
        "tags": (),
    }
    if privacy is not MISSING:
        rec["privacy"] = privacy
    return rec


def _verdicts(cat: Any, obj: Any) -> dict[str, tuple]:
    out = {}
    for name, prof in PRIVACY_PROFILES.items():
        v = cat.admit(obj, prof)
        out[name] = (v.reason, tuple(v.labels), v.weight)
    return out


@pytest.mark.parametrize(
    "raw", [" ", "\t", "\n", "  "], ids=["space", "tab", "newline", "two-spaces"]
)
def test_a_whitespace_object_record_privacy_is_unknown_and_refused(raw: str) -> None:
    """catalog-v1 §4: whitespace-only ObjectRecord privacy is ``unknown`` and fails closed in \
admission."""
    cat = contract()
    got = _verdicts(cat, _record(raw))
    want = _verdicts(cat, _record("unknown"))
    assert got == want, f"privacy={raw!r} 的准入 {got} 应与 privacy='unknown' 相同 {want}"
    for name, (reason, _labels, _w) in got.items():
        assert reason is not None, f"{name}：privacy={raw!r} 被放行（应 fail closed）：{got}"
    assert got["resolve"][0] == "filtered_privacy", f"resolve 理由应为 filtered_privacy：{got}"


@pytest.mark.parametrize("raw", [" ", "\t"], ids=["space", "tab"])
def test_a_whitespace_object_record_dataclass_privacy_fails_closed(raw: str) -> None:
    """Same rule through the ``ObjectRecord`` dataclass: rejected at construction or refused by \
``admit``."""
    cat = contract()
    try:
        obj = cat.ObjectRecord(
            ref="mem:alpha",
            kind="memory",
            privacy=raw,
            lifecycle="active",
            lifecycle_join="ok",
            join_status="ok",
        )
    except (ValueError, TypeError):
        return  # refusing the record at construction is also fail closed
    v = cat.admit(obj, STRICT)
    assert v.reason is not None, f"ObjectRecord(privacy={raw!r}) 在 strict 下被放行：{v}"


@pytest.mark.parametrize("raw", [MISSING, None, ""], ids=["missing", "null", "empty"])
def test_an_absent_or_empty_object_record_privacy_is_still_public(raw: Any) -> None:
    """catalog-v1 §4 / §6.4 C1 control: absent, null or empty ObjectRecord privacy is public."""
    cat = contract()
    got = _verdicts(cat, _record(raw))
    want = _verdicts(cat, _record("public"))
    assert got == want, (
        f"privacy={'<missing>' if raw is MISSING else repr(raw)} 的准入 {got} 应同 public {want}"
    )


# ---------------------------------------------------------------------------
# 契约未写清（不写断言）
# ---------------------------------------------------------------------------
# 1. 〔判断〕大小写变体 ``privacy: Public``：catalog-v1 §4 表按字面比较，没说大小写
#    规整；按字面它属于 "anything else" -> unknown，旁车里再按 §5 fail closed，但
#    契约没有明说比较是否区分大小写，故不断言。
# 2. 〔判断〕两侧带空白的合法值 ``privacy: " local-private "``：§4 只规定纯空白 ->
#    unknown，没说是否 strip 后再查表（§4 的 tag 规则明说 trimming，字段没说）。
#    不断言。
# 3. 〔判断〕非字符串 / 未知值（``1``、``[..]``、``{..}``、``true``、``secret``）：
#    §5 只说 "fail closed"，"fails the build" 只明确用于缺失/空/空白这一组，所以
#    这里接受「构建失败」或「笔记存为 unknown/不入库」两种 fail closed 形态。
# 4. 〔判断〕YAML ``privacy:``（无值）与 ``~`` 都解析为 null，按 "null" 处理。
# 5. 构建失败的退出码数值、错误 code（如 missing_required_field）契约 §5 未固定，
#    只断言非零退出与旧库不变。

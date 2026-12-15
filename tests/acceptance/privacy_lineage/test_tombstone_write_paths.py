"""Acceptance tests for the tombstone write paths (openspec change
'fix-privacy-fail-closed-and-lineage', spec delta 'memory-write').

Black box only: the suite drives the public 'memfw' CLI and the public
native stdio MCP server ('memfw-mcp') through 'pl_support' and never imports
anything under 'src/' or 'packages/'.  Every process runs in the isolated
HOME that 'pl_support' sets up; all data is synthetic.

Spec text covered here (requirement and scenario titles quoted verbatim from
'specs/memory-write/spec.md'):

    ### Requirement: 删除时记录内容哈希墓碑
    #### Scenario: 墓碑不含正文
    #### Scenario: forget hard 删除同样记墓碑

    ### Requirement: 写入口拦截墓碑内容
    #### Scenario: 直接重写被拒
    #### Scenario: 规范化后相同也拦
    #### Scenario: 同正文不同标题也拦
    #### Scenario: 同标题不同正文放行
    #### Scenario: 不同内容不受影响

The two deletion paths the requirement names are exercised: 'memfw delete
<id> --apply' and 'memfw forget run --action hard --apply'.  The hard-forget
path needs a budget that actually bites, so the fixture vault gets
'budget_level: 1MB' plus 'max_count: 0' (both documented 'vault.yaml' keys)
-- with one live memory the FIFO policy then hard-deletes exactly that
memory.

The refusal shape is pinned by the spec (rulings glm-19 / mm-G8): exit code
1, one line of JSON on stdout carrying '{"error": "tombstoned", "status":
"tombstoned"}', and no echo of the refused body.
'pl_support.assert_tombstoned_rejection' asserts exactly that.

The content hash is pinned too (rulings glm-13 / mm-G9): the sha256 of the
*normalised* body (NFKC, stripped, casefolded, internal whitespace runs
collapsed), 64 lowercase hex characters without a prefix.
'pl_support.content_hash' implements that algorithm independently of the
product, so a wrong normalisation on either side shows up as a diff.
"""

from __future__ import annotations

import re
from pathlib import Path

import pl_support

# ---------------------------------------------------------------------------
# Synthetic fixture data
# ---------------------------------------------------------------------------

#: Unique marker that only ever appears inside the synthetic body below.
TARGET_MARKER = "zztombstonemark7f3a"

#: A second, unrelated marker used by the "different content" scenarios.
OTHER_MARKER = "zzothercontent9b21"

TARGET_ID = "zztombstone-target"
TARGET_TITLE = "zztombstone synthetic title"

NL = chr(10)
TAB = chr(9)
CRLF = chr(13) + chr(10)

#: The full-width spelling of the "ABC12" segment of the body (NFKC folds it
#: onto the half-width one).
FULLWIDTH_ABC12 = chr(0xFF21) + chr(0xFF22) + chr(0xFF23) + chr(0xFF11) + chr(0xFF12)

#: Multi-line body so the "line ending style" normalisation variant is real.
#: The "ABC12" segment gives the full-width / half-width variant something to
#: fold; the marker itself stays half-width in every variant so the read-path
#: checks keep working.
TARGET_BODY = (
    "synthetic tombstone probe body line one"
    + NL
    + "marker "
    + TARGET_MARKER
    + " embedded in the body ABC12"
    + NL
    + "synthetic tombstone probe body line three"
)

#: Bodies that differ from 'TARGET_BODY' only by normalisation-insignificant
#: differences -- the five variants the spec names for "规范化后相同也拦":
#: leading/trailing whitespace, line-ending style, internal whitespace
#: amount, letter case and full-width / half-width alphanumerics.
NORMALIZED_VARIANTS: dict[str, str] = {
    "surrounding-whitespace": "  " + TAB + TARGET_BODY + TAB + "  " + NL,
    "crlf-line-endings": TARGET_BODY.replace(NL, CRLF),
    "internal-whitespace": TARGET_BODY.replace("body line one", "body  line   one"),
    "case-different": (
        "SYNTHETIC TOMBSTONE PROBE BODY LINE ONE"
        + NL
        + "marker "
        + TARGET_MARKER
        + " embedded in the body ABC12"
        + NL
        + "SYNTHETIC TOMBSTONE PROBE BODY LINE THREE"
    ),
    "fullwidth-alnum": TARGET_BODY.replace("ABC12", FULLWIDTH_ABC12),
}

#: A Han-only body for the "去掉相邻 CJK 字符之间的空白" clause of the
#: normalisation.  Only U+4E00-9FFF characters are used, so the node does not
#: depend on how the spec's unpinned CJK range treats punctuation or kana.
CJK_TARGET_MARKER = "zztombcjk7b"
CJK_TARGET_ID = "zztombcjk-target"
CJK_TARGET_TITLE = "zztombcjk synthetic title"
CJK_TARGET_BODY = "合成墓碑正文" + NL + "标记" + CJK_TARGET_MARKER + "内容"
CJK_VARIANT_BODY = "合成墓碑正文" + NL + "标 记" + CJK_TARGET_MARKER + "内 容"

#: A 64 character lowercase hex digest, without prefix.
HEX64 = re.compile(r"^[0-9a-f]{64}$")


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _new_vault(tmp_path: Path, name: str, *, hard_forget: bool = False) -> Path:
    """A throwaway vault; the hard-forget variant gets a budget that bites."""
    vault = pl_support.init_vault(tmp_path / name)
    if hard_forget:
        config = (vault / "vault.yaml").read_text(encoding="utf-8")
        config = config.replace("budget_level: 10MB", "budget_level: 1MB")
        if "budget_level: 1MB" not in config:
            config = config.rstrip(NL) + NL + "budget_level: 1MB" + NL
        config = config.rstrip(NL) + NL + "max_count: 0" + NL
        (vault / "vault.yaml").write_text(config, encoding="utf-8")
    return vault


def _add(vault: Path, mid: str, title: str, body: str) -> None:
    """'memfw add --apply' one public synthetic memory."""
    proc = pl_support.run_cli(
        "add",
        "--title",
        title,
        "--body",
        body,
        "-r",
        vault,
        "--id",
        mid,
        "--apply",
        "--privacy",
        "public",
    )
    assert proc.returncode == 0, (
        f"setup: memfw add {mid} exited {proc.returncode}"
        + NL
        + "stdout:"
        + NL
        + proc.stdout
        + NL
        + "stderr:"
        + NL
        + proc.stderr
    )


def _delete(vault: Path, mid: str) -> None:
    """'memfw delete <id> --apply'."""
    proc = pl_support.run_cli("delete", mid, "-r", vault, "--apply")
    assert proc.returncode == 0, (
        f"setup: memfw delete {mid} exited {proc.returncode}"
        + NL
        + "stdout:"
        + NL
        + proc.stdout
        + NL
        + "stderr:"
        + NL
        + proc.stderr
    )


def _forget_hard(vault: Path, mid: str) -> None:
    """'memfw forget run --action hard --apply' on the FIFO policy."""
    proc = pl_support.run_cli(
        "forget",
        "run",
        "--policy",
        "fifo",
        "--action",
        "hard",
        "--scope",
        "all",
        "-r",
        vault,
        "--apply",
    )
    assert proc.returncode == 0, (
        f"setup: memfw forget run exited {proc.returncode}"
        + NL
        + "stdout:"
        + NL
        + proc.stdout
        + NL
        + "stderr:"
        + NL
        + proc.stderr
    )
    payload = pl_support.cli_json(proc)
    applied = payload.get("applied_ids") or []
    assert mid in applied, (
        f"setup: the hard forget did not delete {mid}; applied_ids={applied} "
        f"forgotten_ids={payload.get('forgotten_ids')} "
        f"retained_ids={payload.get('retained_ids')} "
        f"decisions={payload.get('decisions')}"
    )


def _delete_event(vault: Path, mid: str) -> dict:
    """The DELETE event of the event log that belongs to 'mid'."""
    events = pl_support.read_events(vault)
    matches = [
        event
        for event in events
        if str(event.get("kind", "")).lower() == "delete" and event.get("memory_id") == mid
    ]
    assert matches, (
        f"setup: the event log holds no DELETE event for {mid}; "
        f"kinds={[event.get('kind') for event in events]}"
    )
    return matches[-1]


def _assert_content_hash(event: dict, body: str) -> None:
    """Assert the event carries the content hash of 'body' (spec literal)."""
    details = event.get("details")
    assert isinstance(details, dict), (
        "the DELETE event carries no 'details' mapping: " + repr(event)[:600]
    )
    assert "content_hash" in details, (
        "the DELETE event carries no 'details.content_hash' key; details=" + repr(details)[:600]
    )
    value = details["content_hash"]
    assert isinstance(value, str) and HEX64.match(value), (
        "'details.content_hash' is not 64 lowercase hex characters: " + repr(value)
    )
    expected = pl_support.content_hash(body)
    assert value == expected, (
        "'details.content_hash' is not the hash of the normalised body: "
        + repr(value)
        + " != "
        + repr(expected)
    )


def _cli_ids(vault: Path, query: str) -> list[str]:
    """Ids the public CLI read path returns for 'query'."""
    proc = pl_support.run_cli("search", query, "-r", vault, "-n", "50", "--json")
    assert proc.returncode == 0, (
        f"memfw search {query!r} exited {proc.returncode}"
        + NL
        + "stdout:"
        + NL
        + proc.stdout
        + NL
        + "stderr:"
        + NL
        + proc.stderr
    )
    return pl_support.result_ids(pl_support.cli_json(proc))


def _mcp_ids(vault: Path, query: str) -> list[str]:
    """Ids the native stdio MCP read path returns for 'query'."""
    with pl_support.mcp_session(vault, clearance=pl_support.REMOTE_CLEARANCE) as session:
        payload = session.call_json("memory_search", {"query": query, "limit": 50, "mode": "fts"})
    return pl_support.result_ids(payload)


def _memfw_dir_files(vault: Path) -> list[str]:
    """Vault-relative names of every file under the vault's '.memfw/' dir."""
    root = Path(vault) / ".memfw"
    if not root.exists():
        return []
    return sorted(str(path.relative_to(vault)) for path in root.rglob("*") if path.is_file())


def _assert_body_absent(vault: Path, marker: str, context: str) -> None:
    """The deleted body must not be stored where the ruling looks for it.

    Ruling glm-13 scopes the negative assertion to the event log and the files
    under the vault's ``.memfw/`` directory; ``memories/`` is added because a
    deleted body reappearing as an authoritative memory would break the
    deletion itself.  The rest of the vault (a tombstone sidecar at the vault
    root, the candidate area, index files) is deliberately **not** scanned: the
    ruling does not name it and the candidate area is a documented boundary.
    """
    marker_bytes = marker.encode("utf-8")
    event_text = pl_support.event_texts(vault)
    assert marker not in event_text, (
        f"{context}: the deleted body marker {marker!r} appears in the event log"
    )
    leaking = [
        name
        for name in _memfw_dir_files(vault)
        if marker_bytes in (Path(vault) / name).read_bytes()
    ]
    assert not leaking, f"{context}: the deleted body marker {marker!r} is stored in {leaking}"
    memories = Path(vault) / "memories"
    leaking_memories = [
        str(path.relative_to(vault))
        for path in sorted(memories.rglob("*"))
        if path.is_file() and marker_bytes in path.read_bytes()
    ]
    assert not leaking_memories, (
        f"{context}: the deleted body marker {marker!r} is stored in {leaking_memories}"
    )


def _evidence(vault: Path, extra: str = "") -> str:
    """Intermediate values every failure message carries."""
    events = pl_support.read_events(vault)
    kinds = [event.get("kind") for event in events]
    files = sorted(pl_support.vault_snapshot(vault))
    return f"{extra} | event_kinds={kinds} | event_count={len(events)} | vault_files={files}"


def _outcome(proc) -> str:
    """Short, printable description of one CLI invocation."""
    return (
        f"rc={proc.returncode} "
        f"stdout={proc.stdout.strip()[-400:]!r} "
        f"stderr={proc.stderr.strip()[-400:]!r}"
    )


# ---------------------------------------------------------------------------
# Requirement: 删除时记录内容哈希墓碑 / Scenario: 墓碑不含正文
# ---------------------------------------------------------------------------


def test_tombstone_excludes_body(tmp_path: Path) -> None:
    """Requirement: 删除时记录内容哈希墓碑
    Scenario: 墓碑不含正文

    GIVEN 默认配置（开关开启），一条正文含唯一标记串的合成记忆
    WHEN 'memfw delete <id> --apply'
    THEN 'events.jsonl' 中该次 DELETE 事件的 'details.content_hash' 存在且为
    64 位小写十六进制，等于该正文的内容哈希
    AND 标记串不出现在 'events.jsonl' 与 vault 下 '.memfw/' 目录的任何文件里
    """
    vault = _new_vault(tmp_path, "tombstone-body")
    _add(vault, TARGET_ID, TARGET_TITLE, TARGET_BODY)

    body_file = vault / "memories" / f"{TARGET_ID}.md"
    assert body_file.exists(), f"setup: {body_file} was not written"
    marker_bytes = TARGET_MARKER.encode("utf-8")
    assert marker_bytes in body_file.read_bytes(), (
        "setup: the marker is not inside the memory that is about to be "
        "deleted, so the tombstone assertion would be empty"
    )

    _delete(vault, TARGET_ID)

    assert not body_file.exists(), (
        f"setup: {body_file} still exists after the deletion ({_evidence(vault)})"
    )

    # The positive observation point (ruling glm-13): the DELETE event of
    # this deletion carries the content hash of the deleted body.
    event = _delete_event(vault, TARGET_ID)
    _assert_content_hash(event, TARGET_BODY)

    # The negative observation point: neither the event log nor the vault's
    # '.memfw/' directory holds the body itself.
    _assert_body_absent(vault, TARGET_MARKER, "after the deletion")


# ---------------------------------------------------------------------------
# Requirement: 删除时记录内容哈希墓碑 / Scenario: forget hard 删除同样记墓碑
# ---------------------------------------------------------------------------


def test_forget_hard_delete_records_tombstone(tmp_path: Path) -> None:
    """Requirement: 删除时记录内容哈希墓碑
    Scenario: forget hard 删除同样记墓碑

    GIVEN 一条正文含唯一标记串的合成记忆，vault 按公开文档配置预算使 hard
    删除会真实发生（如 'max_count: 0'）
    WHEN 'memfw forget run --action hard --apply' 删除该记忆
    THEN 对应 DELETE 事件带 'details.content_hash'（64 位小写十六进制），
    标记串不出现在事件日志与 '.memfw/' 下
    AND 随后用相同正文 'memfw add --apply' 被拒（形态同「直接重写被拒」）
    """
    vault = _new_vault(tmp_path, "forget-hard", hard_forget=True)
    _add(vault, TARGET_ID, TARGET_TITLE, TARGET_BODY)

    body_file = vault / "memories" / f"{TARGET_ID}.md"
    assert body_file.exists(), f"setup: {body_file} was not written"

    _forget_hard(vault, TARGET_ID)

    assert not body_file.exists(), (
        f"setup: {body_file} still exists after the hard forget ({_evidence(vault)})"
    )

    event = _delete_event(vault, TARGET_ID)
    _assert_content_hash(event, TARGET_BODY)

    _assert_body_absent(vault, TARGET_MARKER, "after the hard forget")

    proc = pl_support.run_cli(
        "add",
        "--title",
        TARGET_TITLE,
        "--body",
        TARGET_BODY,
        "-r",
        vault,
        "--id",
        "zztombstone-forget-readd",
        "--apply",
        "--privacy",
        "public",
    )
    pl_support.assert_tombstoned_rejection(proc, marker=TARGET_MARKER, body=TARGET_BODY)


# ---------------------------------------------------------------------------
# Requirement: 写入口拦截墓碑内容 / Scenario: 直接重写被拒
# ---------------------------------------------------------------------------


def test_readd_same_content_rejected(tmp_path: Path) -> None:
    """Requirement: 写入口拦截墓碑内容
    Scenario: 直接重写被拒

    GIVEN 一条合成记忆被 'memfw delete --apply' 删除
    WHEN 用相同标题与正文执行 'memfw add --apply'
    THEN 退出码 1，stdout 为单行 JSON
    '{"error": "tombstoned", "status": "tombstoned"}'，输出不含正文标记串；
    任何读入口检索不到该内容
    """
    vault = _new_vault(tmp_path, "readd-same")
    _add(vault, TARGET_ID, TARGET_TITLE, TARGET_BODY)

    # Positive control: both read paths can see the memory before deletion.
    cli_ids = _cli_ids(vault, TARGET_MARKER)
    mcp_ids = _mcp_ids(vault, TARGET_MARKER)
    assert TARGET_ID in cli_ids, (
        f"setup: the CLI read path cannot see {TARGET_ID} before the deletion (cli_ids={cli_ids})"
    )
    assert TARGET_ID in mcp_ids, (
        f"setup: the native MCP read path cannot see {TARGET_ID} before the "
        f"deletion (mcp_ids={mcp_ids})"
    )

    _delete(vault, TARGET_ID)

    cli_ids = _cli_ids(vault, TARGET_MARKER)
    mcp_ids = _mcp_ids(vault, TARGET_MARKER)
    assert TARGET_ID not in cli_ids, (
        f"after the deletion the CLI read path still returns {cli_ids} ({_evidence(vault)})"
    )
    assert TARGET_ID not in mcp_ids, (
        f"after the deletion the native MCP read path still returns {mcp_ids} ({_evidence(vault)})"
    )

    proc = pl_support.run_cli(
        "add",
        "--title",
        TARGET_TITLE,
        "--body",
        TARGET_BODY,
        "-r",
        vault,
        "--id",
        "zztombstone-readd-same",
        "--apply",
        "--privacy",
        "public",
    )
    pl_support.assert_tombstoned_rejection(proc, marker=TARGET_MARKER, body=TARGET_BODY)

    cli_ids = _cli_ids(vault, TARGET_MARKER)
    mcp_ids = _mcp_ids(vault, TARGET_MARKER)
    assert not cli_ids, (
        "the rejected content is still retrievable through the CLI read path: "
        f"cli_ids={cli_ids} ({_evidence(vault)})"
    )
    assert not mcp_ids, (
        "the rejected content is still retrievable through the native MCP "
        f"read path: mcp_ids={mcp_ids} ({_evidence(vault)})"
    )


# ---------------------------------------------------------------------------
# Requirement: 写入口拦截墓碑内容 / Scenario: 规范化后相同也拦
# ---------------------------------------------------------------------------


def test_readd_normalized_same_content_rejected(tmp_path: Path) -> None:
    """Requirement: 写入口拦截墓碑内容
    Scenario: 规范化后相同也拦

    GIVEN 同上被删除的记忆
    WHEN 分别用以下变体正文执行 'memfw add --apply'：只差首尾空白；换行风格
    不同（CRLF 与 LF）；内部空白数量不同；大小写不同；全角/半角字母数字不同
    THEN 每个变体都被拒，形态同「直接重写被拒」
    """
    vault = _new_vault(tmp_path, "readd-normalized")
    _add(vault, TARGET_ID, TARGET_TITLE, TARGET_BODY)

    cli_ids = _cli_ids(vault, TARGET_MARKER)
    mcp_ids = _mcp_ids(vault, TARGET_MARKER)
    assert TARGET_ID in cli_ids, (
        f"setup: the CLI read path cannot see {TARGET_ID} before the deletion (cli_ids={cli_ids})"
    )
    assert TARGET_ID in mcp_ids, (
        f"setup: the native MCP read path cannot see {TARGET_ID} before the "
        f"deletion (mcp_ids={mcp_ids})"
    )

    _delete(vault, TARGET_ID)

    # Every variant must normalise onto the deleted body, otherwise the
    # scenario would not test what it claims to test.
    expected = pl_support.content_hash(TARGET_BODY)
    for name, body in NORMALIZED_VARIANTS.items():
        assert pl_support.content_hash(body) == expected, (
            f"setup: the variant {name!r} does not normalise onto the deleted "
            f"body ({pl_support.content_hash(body)} != {expected})"
        )

    accepted: list[tuple[str, object]] = []
    for name, body in NORMALIZED_VARIANTS.items():
        proc = pl_support.run_cli(
            "add",
            "--title",
            TARGET_TITLE,
            "--body",
            body,
            "-r",
            vault,
            "--id",
            f"zztombstone-readd-{name}",
            "--apply",
            "--privacy",
            "public",
        )
        if proc.returncode == 0:
            accepted.append((name, proc))
            continue
        pl_support.assert_tombstoned_rejection(proc, marker=TARGET_MARKER, body=body)

    assert not accepted, (
        "normalised variants of the tombstoned body were accepted: "
        + "; ".join(f"{name}: {_outcome(proc)}" for name, proc in accepted)
        + f" ({_evidence(vault)})"
    )

    cli_ids = _cli_ids(vault, TARGET_MARKER)
    mcp_ids = _mcp_ids(vault, TARGET_MARKER)
    assert not cli_ids, (
        "the rejected normalised content is still retrievable through the CLI "
        f"read path: cli_ids={cli_ids} ({_evidence(vault)})"
    )
    assert not mcp_ids, (
        "the rejected normalised content is still retrievable through the "
        f"native MCP read path: mcp_ids={mcp_ids} ({_evidence(vault)})"
    )


# ---------------------------------------------------------------------------
# Requirement: 写入口拦截墓碑内容 / Scenario: 同正文不同标题也拦
# ---------------------------------------------------------------------------


def test_readd_same_body_other_title_rejected(tmp_path: Path) -> None:
    """Requirement: 写入口拦截墓碑内容
    Scenario: 同正文不同标题也拦

    GIVEN 同上被删除的记忆
    WHEN 用另一个标题、相同正文执行 'memfw add --apply'
    THEN 被拒，形态同「直接重写被拒」（标题不参与哈希）
    """
    vault = _new_vault(tmp_path, "readd-other-title")
    _add(vault, TARGET_ID, TARGET_TITLE, TARGET_BODY)

    cli_ids = _cli_ids(vault, TARGET_MARKER)
    assert TARGET_ID in cli_ids, (
        f"setup: the CLI read path cannot see {TARGET_ID} before the deletion (cli_ids={cli_ids})"
    )

    _delete(vault, TARGET_ID)

    other_title = TARGET_TITLE + " (second title)"
    proc = pl_support.run_cli(
        "add",
        "--title",
        other_title,
        "--body",
        TARGET_BODY,
        "-r",
        vault,
        "--id",
        "zztombstone-readd-other-title",
        "--apply",
        "--privacy",
        "public",
    )
    pl_support.assert_tombstoned_rejection(proc, marker=TARGET_MARKER, body=TARGET_BODY)

    cli_ids = _cli_ids(vault, TARGET_MARKER)
    assert not cli_ids, (
        "the rejected content is still retrievable through the CLI read path: "
        f"cli_ids={cli_ids} ({_evidence(vault)})"
    )


def test_readd_cjk_internal_whitespace_variant_rejected(tmp_path: Path) -> None:
    """Requirement: 写入口拦截墓碑内容
    Scenario: 规范化后相同也拦

    spec 的规范化含「去掉相邻 CJK 字符之间的空白」；本节点用只含汉字的正文
    覆盖它，不依赖未钉死的 CJK 标点 / 假名范围。

    GIVEN 一条正文为汉字的合成记忆被 'memfw delete --apply' 删除
    WHEN 用只在相邻汉字之间多了空白的变体正文执行 'memfw add --apply'
    THEN 被拒，形态同「直接重写被拒」；任何读入口检索不到该内容
    """
    vault = _new_vault(tmp_path, "readd-cjk")
    _add(vault, CJK_TARGET_ID, CJK_TARGET_TITLE, CJK_TARGET_BODY)
    _delete(vault, CJK_TARGET_ID)

    assert pl_support.content_hash(CJK_VARIANT_BODY) == pl_support.content_hash(CJK_TARGET_BODY), (
        "setup: the CJK variant does not normalise onto the deleted body ("
        f"{pl_support.content_hash(CJK_VARIANT_BODY)} != "
        f"{pl_support.content_hash(CJK_TARGET_BODY)})"
    )

    proc = pl_support.run_cli(
        "add",
        "--title",
        CJK_TARGET_TITLE,
        "--body",
        CJK_VARIANT_BODY,
        "-r",
        vault,
        "--id",
        "zztombcjk-readd",
        "--apply",
        "--privacy",
        "public",
    )
    pl_support.assert_tombstoned_rejection(proc, marker=CJK_TARGET_MARKER, body=CJK_VARIANT_BODY)

    cli_ids = _cli_ids(vault, CJK_TARGET_MARKER)
    assert not cli_ids, (
        "the rejected CJK variant is still retrievable through the CLI read "
        f"path: cli_ids={cli_ids} ({_evidence(vault)})"
    )


# ---------------------------------------------------------------------------
# Requirement: 写入口拦截墓碑内容 / Scenario: 同标题不同正文放行
# ---------------------------------------------------------------------------


def test_readd_same_title_other_body_allowed(tmp_path: Path) -> None:
    """Requirement: 写入口拦截墓碑内容
    Scenario: 同标题不同正文放行

    GIVEN 同上被删除的记忆
    WHEN 用相同标题、不同正文执行 'memfw add --apply'
    THEN 正常入库（退出码 0），新正文可被检索
    """
    vault = _new_vault(tmp_path, "readd-same-title")
    _add(vault, TARGET_ID, TARGET_TITLE, TARGET_BODY)
    _delete(vault, TARGET_ID)

    other_body = f"synthetic unrelated body with marker {OTHER_MARKER} inside"
    proc = pl_support.run_cli(
        "add",
        "--title",
        TARGET_TITLE,
        "--body",
        other_body,
        "-r",
        vault,
        "--id",
        "zztombstone-same-title",
        "--apply",
        "--privacy",
        "public",
    )
    assert proc.returncode == 0, (
        f"a different body under the same title was rejected: {_outcome(proc)} ({_evidence(vault)})"
    )

    cli_ids = _cli_ids(vault, OTHER_MARKER)
    mcp_ids = _mcp_ids(vault, OTHER_MARKER)
    assert "zztombstone-same-title" in cli_ids, (
        "the accepted different body is not retrievable through the CLI read "
        f"path: cli_ids={cli_ids} ({_evidence(vault)})"
    )
    assert "zztombstone-same-title" in mcp_ids, (
        "the accepted different body is not retrievable through the native "
        f"MCP read path: mcp_ids={mcp_ids} ({_evidence(vault)})"
    )


# ---------------------------------------------------------------------------
# Requirement: 写入口拦截墓碑内容 / Scenario: 不同内容不受影响
# ---------------------------------------------------------------------------


def test_readd_different_content_allowed(tmp_path: Path) -> None:
    """Requirement: 写入口拦截墓碑内容
    Scenario: 不同内容不受影响

    GIVEN 同上被删除的记忆
    WHEN 用不同正文执行 'memfw add --apply'
    THEN 正常入库（退出码 0）
    """
    vault = _new_vault(tmp_path, "readd-different")
    _add(vault, TARGET_ID, TARGET_TITLE, TARGET_BODY)
    _delete(vault, TARGET_ID)

    other_body = f"synthetic unrelated body with marker {OTHER_MARKER} inside"
    proc = pl_support.run_cli(
        "add",
        "--title",
        TARGET_TITLE + " (unrelated title)",
        "--body",
        other_body,
        "-r",
        vault,
        "--id",
        "zztombstone-other",
        "--apply",
        "--privacy",
        "public",
    )
    assert proc.returncode == 0, (
        f"a different body was rejected: {_outcome(proc)} ({_evidence(vault)})"
    )

    cli_ids = _cli_ids(vault, OTHER_MARKER)
    mcp_ids = _mcp_ids(vault, OTHER_MARKER)
    assert "zztombstone-other" in cli_ids, (
        "the accepted different body is not retrievable through the CLI read "
        f"path: cli_ids={cli_ids} ({_evidence(vault)})"
    )
    assert "zztombstone-other" in mcp_ids, (
        "the accepted different body is not retrievable through the native "
        f"MCP read path: mcp_ids={mcp_ids} ({_evidence(vault)})"
    )

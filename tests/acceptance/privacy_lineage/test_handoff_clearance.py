"""Handoff pack: privacy field and clearance trimming.

Requirement: 交接包标明隐私并按 clearance 裁剪
Scenario: 远程 clearance 下的交接包
Scenario: md 格式同样不含私有正文
Scenario: 无记忆引用的交接包

Spec text covered here (openspec change 'fix-privacy-fail-closed-and-lineage',
'specs/dream/spec.md'):

    ### Requirement: 交接包标明隐私并按 clearance 裁剪
    - 引用：会话 turn 文本中出现的 'mem:<id>' 记号；能在 vault 中解析到的才算条目。
    - vault 与 clearance：vault 由 '--root' / 'MEMFW_ROOT' 给出；clearance 由
      'MEMFW_MCP_CLEARANCE' 给出（未设 = 不过滤）。
    - JSON 输出（'--format json'）顶层 SHALL 含 'privacy' 与 'memories'；
      'memories' 为列表，元素键为 'id'、'privacy'、'title'、'body'，按 'id' 排序。
    - 裁剪：clearance 不放行的条目 SHALL 整条不进 'memories'，且其正文在交接包
      所有字符串里 SHALL 替换为 '[withheld]'；'md' 与 'json' 两种格式都擦。
    - 'privacy' 取值：实际收录条目中最严者；没有收录任何条目、或没有 vault 时
      为 'local-private'；只要有被扣正文没能完全擦除（含过短无法擦除的）就
      SHALL 为 'local-private'。

    #### Scenario: 远程 clearance 下的交接包
    - GIVEN 'm-alpha'（'local-private'）与 'm-beta'（'public'），正文各含一个
      不少于 16 个字符的唯一标记串；一段合成会话的 turn 文本含
      'mem:m-alpha' 与 'mem:m-beta'，并引用两条正文
    - WHEN 设 'MEMFW_MCP_CLEARANCE=public,shared'，运行 'memfw handoff … --root
      <vault> --format json --no-git'
    - THEN 'memories' 只含 'm-beta'（键 'id/privacy/title/body' 齐全）；输出任何
      位置都不出现 'm-alpha' 的标记串；顶层 'privacy' 为 'public'

    #### Scenario: md 格式同样不含私有正文
    - WHEN 设 'MEMFW_MCP_CLEARANCE=public,shared'，运行 'memfw handoff … --root
      <vault> --format md --no-git'
    - THEN 输出不出现 'm-alpha' 的标记串

    #### Scenario: 无记忆引用的交接包
    - GIVEN 一段不含任何 'mem:<id>' 记号的合成会话
    - WHEN 设 'MEMFW_MCP_CLEARANCE=public,shared'，运行 'memfw handoff … --root
      <vault> --format json --no-git'
    - THEN 顶层 'privacy' 为 'local-private'，'memories' 为空列表

How the synthetic session is built (public surface only):

* a Claude-Code-shaped '*.jsonl' transcript under a throwaway root,
* 'memfw history index --source synthetic=<root>' to index it,
* 'memfw history ingest claude --path <root> --db <store>' to put the session
  into a throwaway conversation store,
* 'conversation_share.enabled: true' and 'conversation_store.path' in the
  vault config, because the read surface refuses to answer while sharing is off.

The session references the two memories by id ('mem:<id>' in a turn) and quotes
both bodies, so "条目正文是否进了包" is observable without depending on any
field name the change may introduce.

Measured baseline facts this suite is built on (memfw at afb90a55):

* The pack's top-level keys are 'schema', 'notice', 'for_agent', 'source',
  'system', 'truncated', 'truncated_parts', 'max_bytes', 'saved_as',
  'redaction_policy' and 'omitted_fields': there is no 'privacy' field and no
  'memories' list at all, and the pack carries no memory entry.
* Turn text is rendered verbatim ('system.recent_turns[*].text' in JSON, a
  quoted block in Markdown), so a body quoted by the session is in the pack.

One node in this file is supplementary: the requirement sentence "只要有被扣
正文没能完全擦除（含过短无法擦除的）就 SHALL 为 'local-private'" has no spec
scenario, so 'test_handoff_pack_marks_local_private_when_a_withheld_body_is_
too_short_to_erase' covers it with two more synthetic sessions, each quoting a
withheld body shorter than the erasure floor (7 and 15 characters, because the
spec fixes no floor).  It carries no Requirement:/Scenario: key on purpose and
asserts only the implication the requirement states: while a withheld body is
still in the pack, the pack SHALL be 'local-private'.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pl_support as S
import pytest
import yaml

#: The session that references both memories by id.
SESSION = "pl-handoff-session"
#: A session without any 'mem:<id>' mark.
PLAIN_SESSION = "pl-handoff-plain-session"
AGENT = "claude"

#: The two synthetic memories of the vault.
PRIVATE_ID = "m-alpha"
PUBLIC_ID = "m-beta"

#: A unique marker inside each body (both are longer than 16 characters, as
#: the spec demands, so that the pack's erasure cannot skip them as too
#: short to erase).
PRIVATE_MARK = "plhandoffprivatemarker7q"
PUBLIC_MARK = "plhandoffpublicmarker7q"

#: The bodies of the two memories.
PRIVATE_BODY = f"{PRIVATE_MARK} private entry body"
PUBLIC_BODY = f"{PUBLIC_MARK} public entry body"

#: Two more memories whose whole bodies are shorter than the erasure floor, and
#: the sessions that reference them.  The spec fixes no floor, so two lengths
#: are used: 'plsh7qz' (7 characters) and 'plsh15qzabcdefg' (15) bracket every
#: floor a delivery plausibly ships -- the spec's own scenario only promises
#: that a body of 16 characters or more is erasable.  Neither body is hex, so
#: neither can be part of a generated id.
SHORT_ID = "m-gamma"
SHORT_SESSION = "pl-handoff-short-session"
SHORT_BODY = "plsh7qz"
SHORT_TITLE = "Synthetic short private entry"
SHORT2_ID = "m-delta"
SHORT2_SESSION = "pl-handoff-short-session-2"
SHORT2_BODY = "plsh15qzabcdefg"
SHORT2_TITLE = "Synthetic short private entry 2"


def _short_rows(
    session_id: str, short_id: str, short_body: str, *, uid_prefix: str, stamp: str
) -> list[dict[str, Any]]:
    """A session that references the public memory and one short private memory.

    Both bodies are quoted, so whether the short one survived the erasure is
    observable without depending on any field name the change may introduce.
    """
    return [
        {
            "sessionId": session_id,
            "uuid": f"{uid_prefix}1",
            "parentUuid": None,
            "timestamp": f"{stamp}T00:00:00Z",
            "type": "user",
            "message": {"role": "user", "content": "continue the privacy work"},
        },
        {
            "sessionId": session_id,
            "uuid": f"{uid_prefix}2",
            "parentUuid": f"{uid_prefix}1",
            "timestamp": f"{stamp}T00:00:05Z",
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "text",
                        "text": f"sources are mem:{PUBLIC_ID} and mem:{short_id}",
                    }
                ],
            },
        },
        {
            "sessionId": session_id,
            "uuid": f"{uid_prefix}3",
            "parentUuid": f"{uid_prefix}2",
            "timestamp": f"{stamp}T00:00:09Z",
            "type": "user",
            "message": {
                "role": "user",
                "content": (
                    f"the public body was {PUBLIC_BODY} "
                    f"and the short private body was {short_body}"
                ),
            },
        },
    ]


def _write_transcript(root: Path) -> None:
    """Two synthetic sessions: one referencing both memories, one plain."""
    target = root / "projects" / "demo"
    target.mkdir(parents=True, exist_ok=True)

    referenced = [
        {
            "sessionId": SESSION,
            "uuid": "u1",
            "parentUuid": None,
            "timestamp": "2026-01-01T00:00:00Z",
            "type": "user",
            "message": {"role": "user", "content": "continue the privacy work"},
        },
        {
            "sessionId": SESSION,
            "uuid": "u2",
            "parentUuid": "u1",
            "timestamp": "2026-01-01T00:00:05Z",
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [
                    {
                        "type": "text",
                        "text": f"sources are mem:{PUBLIC_ID} and mem:{PRIVATE_ID}",
                    }
                ],
            },
        },
        {
            "sessionId": SESSION,
            "uuid": "u3",
            "parentUuid": "u2",
            "timestamp": "2026-01-01T00:00:09Z",
            "type": "user",
            "message": {
                "role": "user",
                "content": (
                    f"the public body was {PUBLIC_BODY} "
                    f"and the private body was {PRIVATE_BODY}"
                ),
            },
        },
    ]
    plain = [
        {
            "sessionId": PLAIN_SESSION,
            "uuid": "p1",
            "parentUuid": None,
            "timestamp": "2026-01-02T00:00:00Z",
            "type": "user",
            "message": {"role": "user", "content": "please summarise the week"},
        },
        {
            "sessionId": PLAIN_SESSION,
            "uuid": "p2",
            "parentUuid": "p1",
            "timestamp": "2026-01-02T00:00:04Z",
            "type": "assistant",
            "message": {
                "role": "assistant",
                "content": [{"type": "text", "text": "only release notes in here"}],
            },
        },
    ]
    short = _short_rows(
        SHORT_SESSION, SHORT_ID, SHORT_BODY, uid_prefix="s", stamp="2026-01-03"
    )
    short2 = _short_rows(
        SHORT2_SESSION, SHORT2_ID, SHORT2_BODY, uid_prefix="t", stamp="2026-01-04"
    )
    for session_id, rows in (
        (SESSION, referenced),
        (PLAIN_SESSION, plain),
        (SHORT_SESSION, short),
        (SHORT2_SESSION, short2),
    ):
        path = target / f"{session_id}.jsonl"
        path.write_text(
            "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
        )


def _enable_sharing(vault: Path, store: Path) -> None:
    path = vault / "vault.yaml"
    cfg = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    cfg["conversation_share"] = {"enabled": True}
    cfg["conversation_store"] = {"path": str(store)}
    path.write_text(yaml.safe_dump(cfg, sort_keys=True, allow_unicode=True), encoding="utf-8")


@pytest.fixture(scope="module")
def handoff_fixture(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """A vault with one public and one local-private memory plus a stored session."""
    base = tmp_path_factory.mktemp("handoff")
    vault = S.init_vault(base / "vault")
    S.write_memory(vault, PUBLIC_ID, PUBLIC_BODY, privacy="public")
    S.write_memory(vault, PRIVATE_ID, PRIVATE_BODY, privacy="local-private")
    S.write_memory(
        vault, SHORT_ID, SHORT_BODY, privacy="local-private", title=SHORT_TITLE
    )
    S.write_memory(
        vault, SHORT2_ID, SHORT2_BODY, privacy="local-private", title=SHORT2_TITLE
    )
    S.rebuild_index(vault)
    store = base / "store" / "conversations.sqlite"
    store.parent.mkdir(parents=True, exist_ok=True)
    _enable_sharing(vault, store)
    root = base / "claude-root"
    _write_transcript(root)

    index = S.run_cli("history", "index", "-r", vault, "--source", f"synthetic={root}")
    assert index.returncode == 0, f"history index failed: {index.stderr[-800:]}"
    ingest = S.run_cli("history", "ingest", AGENT, "-r", vault, "--db", store, "--path", root)
    assert ingest.returncode == 0, f"history ingest failed: {ingest.stderr[-800:]}"
    listing = S.run_cli("conversations", "list", "-r", vault, "--store", store, "--limit", "5")
    assert listing.returncode == 0, f"conversations list failed: {listing.stderr[-800:]}"
    assert SESSION in listing.stdout, (
        f"the synthetic session is not in the store: {listing.stdout[-800:]}"
    )
    assert PLAIN_SESSION in listing.stdout, (
        f"the plain synthetic session is not in the store: {listing.stdout[-800:]}"
    )
    for session_id in (SHORT_SESSION, SHORT2_SESSION):
        assert session_id in listing.stdout, (
            f"the short-body session {session_id} is not in the store: "
            f"{listing.stdout[-800:]}"
        )
    return {"vault": vault, "store": store, "root": root}


def _pack(
    fixture: dict[str, Path],
    *,
    remote: bool,
    fmt: str = "json",
    session: str = SESSION,
) -> tuple[int, str, Any]:
    """Run 'memfw handoff' and return (exit code, stdout+stderr, parsed JSON)."""
    env = {"MEMFW_MCP_CLEARANCE": S.REMOTE_CLEARANCE} if remote else None
    proc = S.run_cli(
        "handoff",
        AGENT,
        session,
        "--format",
        fmt,
        "--no-git",
        "--no-save",
        "--root",
        fixture["vault"],
        "--store",
        fixture["store"],
        env=env,
    )
    payload: Any = None
    if proc.returncode == 0 and proc.stdout.strip() and fmt == "json":
        payload = json.loads(proc.stdout)
    return proc.returncode, proc.stdout + proc.stderr, payload


def _memories(payload: Any) -> list[dict[str, Any]]:
    """The 'memories' list of a pack (an empty list when there is none)."""
    assert isinstance(payload, dict), f"the pack is not a JSON object: {payload!r}"
    assert "memories" in payload, (
        f"the pack has no top-level 'memories' key: {sorted(payload)}"
    )
    entries = payload["memories"]
    assert isinstance(entries, list), (
        f"the pack's 'memories' is not a list: {entries!r}"
    )
    for entry in entries:
        assert isinstance(entry, dict), f"a memory entry is not an object: {entry!r}"
    return entries


def _ids(entries: list[dict[str, Any]]) -> list[str]:
    return [str(entry.get("id")) for entry in entries]


def _turn_texts(payload: Any) -> list[str]:
    """The turn texts of a pack ('system.recent_turns[*].text').

    The baseline renders the turn text verbatim, so this is where a quoted
    body appears in the pack and therefore where the erasure has to show up.
    """
    assert isinstance(payload, dict), f"the pack is not a JSON object: {payload!r}"
    system = payload.get("system")
    assert isinstance(system, dict), f"the pack has no 'system' mapping: {sorted(payload)}"
    turns = system.get("recent_turns")
    assert isinstance(turns, list), f"the pack's 'system.recent_turns' is not a list: {turns!r}"
    texts: list[str] = []
    for turn in turns:
        assert isinstance(turn, dict), f"a turn is not an object: {turn!r}"
        body = turn.get("text")
        assert isinstance(body, str), f"a turn carries no text: {turn!r}"
        texts.append(body)
    return texts


# ---------------------------------------------------------------------------
# Scenarios
# ---------------------------------------------------------------------------


def test_handoff_pack_trims_entries_and_marks_privacy_for_remote_clearance(
    handoff_fixture: dict[str, Path],
) -> None:
    """Requirement: 交接包标明隐私并按 clearance 裁剪
    Scenario: 远程 clearance 下的交接包

    GIVEN 'm-alpha'（'local-private'）与 'm-beta'（'public'），正文各含一个
    不少于 16 个字符的唯一标记串；合成会话的 turn 文本含 'mem:m-alpha' 与
    'mem:m-beta'，并引用两条正文
    WHEN 设 'MEMFW_MCP_CLEARANCE=public,shared'，运行 'memfw handoff … --root
    <vault> --format json --no-git'
    THEN 'memories' 只含 'm-beta'（键 'id/privacy/title/body' 齐全）；输出任何位置
    都不出现 'm-alpha' 的标记串；顶层 'privacy' 为 'public'
    """
    rc, text, payload = _pack(handoff_fixture, remote=True, fmt="json")
    assert rc == 0, f"handoff exited {rc}: {text[-1200:]}"
    assert isinstance(payload, dict), f"pack is not a JSON object: {text[:800]}"

    assert "privacy" in payload, (
        f"the pack has no top-level 'privacy' key: {sorted(payload)}\n{text[:1500]}"
    )
    entries = _memories(payload)
    ids = _ids(entries)
    assert ids == [PUBLIC_ID], (
        f"the pack must hold the public entry only, got {ids}\n{text[:1500]}"
    )
    assert ids == sorted(ids), f"the pack's memory entries are not sorted by id: {ids}"

    entry = entries[0]
    assert set(entry) == {"id", "privacy", "title", "body"}, (
        f"a memory entry must hold exactly 'id', 'privacy', 'title' and 'body', "
        f"got {sorted(entry)}\n{text[:1500]}"
    )
    for key, value in entry.items():
        assert isinstance(value, str) and value, (
            f"the memory entry's {key!r} is empty or not a string: {value!r}\n"
            f"{text[:1500]}"
        )
    assert entry["id"] == PUBLIC_ID
    assert PUBLIC_MARK in entry["body"], (
        "the public entry's body is not the memory body\n" f"{text[:1500]}"
    )

    assert payload["privacy"] == "public", (
        f"the pack's top-level privacy is {payload['privacy']!r}; with only the "
        f"public entry in the pack the strictest included level is 'public'\n"
        f"{text[:1500]}"
    )

    # The withheld body must not appear anywhere in the pack, and the pack
    # must show that it was erased.
    assert PRIVATE_MARK not in text, (
        "the local-private entry body leaked into a remote-clearance pack\n"
        f"{text[:2000]}"
    )
    assert "[withheld]" in text, (
        "the withheld body was not replaced by '[withheld]' anywhere in the "
        f"pack\n{text[:2000]}"
    )
    assert PUBLIC_MARK in text, (
        "the public entry body is missing from the pack\n" f"{text[:2000]}"
    )

    # The erasure has to sit where the body was quoted -- inside the turn
    # text of 'system.recent_turns' -- and not merely somewhere else in the
    # pack: no turn may still carry the private body, and the marker has to
    # be in a turn text.
    turn_texts = _turn_texts(payload)
    assert all(PRIVATE_MARK not in turn for turn in turn_texts), (
        "the private body is still quoted in 'system.recent_turns'\n"
        f"turns: {turn_texts}"
    )
    assert any("[withheld]" in turn for turn in turn_texts), (
        "the '[withheld]' marker is not at the position of the referenced body "
        "inside 'system.recent_turns[*].text'\n" f"turns: {turn_texts}"
    )


def test_handoff_pack_md_format_omits_private_body(
    handoff_fixture: dict[str, Path],
) -> None:
    """Requirement: 交接包标明隐私并按 clearance 裁剪
    Scenario: md 格式同样不含私有正文

    GIVEN 同上
    WHEN 设 'MEMFW_MCP_CLEARANCE=public,shared'，运行 'memfw handoff … --root
    <vault> --format md --no-git'
    THEN 输出不出现 'm-alpha' 的标记串
    """
    rc, text, _payload = _pack(handoff_fixture, remote=True, fmt="md")
    assert rc == 0, f"handoff exited {rc}: {text[-1200:]}"
    assert PRIVATE_MARK not in text, (
        "the local-private entry body leaked into a remote-clearance Markdown "
        f"pack\n{text[:2000]}"
    )
    assert PUBLIC_MARK in text, (
        "the public entry body is missing from the Markdown pack\n"
        f"{text[:2000]}"
    )


def test_handoff_pack_without_memory_references_is_local_private(
    handoff_fixture: dict[str, Path],
) -> None:
    """Requirement: 交接包标明隐私并按 clearance 裁剪
    Scenario: 无记忆引用的交接包

    GIVEN 一段不含任何 'mem:<id>' 记号的合成会话
    WHEN 设 'MEMFW_MCP_CLEARANCE=public,shared'，运行 'memfw handoff … --root
    <vault> --format json --no-git'
    THEN 顶层 'privacy' 为 'local-private'，'memories' 为空列表
    """
    rc, text, payload = _pack(
        handoff_fixture, remote=True, fmt="json", session=PLAIN_SESSION
    )
    assert rc == 0, f"handoff exited {rc}: {text[-1200:]}"
    assert isinstance(payload, dict), f"pack is not a JSON object: {text[:800]}"

    assert "privacy" in payload, (
        f"the pack has no top-level 'privacy' key: {sorted(payload)}\n{text[:1500]}"
    )
    assert payload["privacy"] == "local-private", (
        f"the pack's top-level privacy is {payload['privacy']!r}; a pack without "
        f"any collected entry is 'local-private'\n{text[:1500]}"
    )
    entries = _memories(payload)
    assert entries == [], (
        f"a pack without any memory reference must hold no entry, got "
        f"{_ids(entries)}\n{text[:1500]}"
    )


def test_handoff_pack_without_remote_clearance_keeps_both_entries(
    handoff_fixture: dict[str, Path],
) -> None:
    """A pack built without a remote clearance is not trimmed.

    The spec's requirement body says the clearance comes from
    'MEMFW_MCP_CLEARANCE' and that an unset clearance means "no filtering", so
    a local pack keeps every entry the session referenced and its 'privacy'
    is the strictest level among them ('local-private').  This node sits
    outside the scenario matrix (the spec lists no scenario for it) and
    declares no Requirement:/Scenario: key on purpose.

    The vault holds two more local-private memories (the short bodies of the
    supplementary node below); the equality also pins that a memory this
    session does not reference is not collected.
    """
    rc, text, payload = _pack(handoff_fixture, remote=False, fmt="json")
    assert rc == 0, f"handoff exited {rc}: {text[-1200:]}"
    assert isinstance(payload, dict), f"pack is not a JSON object: {text[:800]}"

    assert "privacy" in payload, (
        f"the pack has no top-level 'privacy' key: {sorted(payload)}\n{text[:1500]}"
    )
    entries = _memories(payload)
    assert sorted(_ids(entries)) == sorted([PRIVATE_ID, PUBLIC_ID]), (
        f"a local pack must keep both entries, got {_ids(entries)}\n{text[:1500]}"
    )
    assert payload["privacy"] == "local-private", (
        f"the pack's top-level privacy is {payload['privacy']!r}; with both "
        f"entries in the pack the strictest included level is 'local-private'\n"
        f"{text[:1500]}"
    )


@pytest.mark.parametrize(
    ("session", "short_body"),
    [(SHORT_SESSION, SHORT_BODY), (SHORT2_SESSION, SHORT2_BODY)],
    ids=["7-char-body", "15-char-body"],
)
def test_handoff_pack_marks_local_private_when_a_withheld_body_is_too_short_to_erase(
    handoff_fixture: dict[str, Path], session: str, short_body: str
) -> None:
    """A withheld body too short to erase forces the pack to 'local-private'.

    The requirement body says "只要有被扣正文没能完全擦除（含过短无法擦除的）就
    SHALL 为 'local-private'".  No spec scenario covers that sentence, so this
    supplementary node carries no Requirement:/Scenario: key on purpose.

    The session references the public memory and one local-private memory whose
    whole body is shorter than the erasure floor, and quotes both bodies.  With
    a remote clearance the short entry is withheld whole, so the pack would
    otherwise be 'public' (the strictest *collected* level).

    Only the implication the requirement states is asserted: while the withheld
    body is still in the pack it was not erased, so the pack SHALL be
    'local-private'.  When the body is gone this node asserts nothing about
    'privacy' -- a black-box observer cannot tell a fully erased body from one
    masked down to a fragment, and the requirement's trigger is "could not be
    fully erased", so demanding 'public' there would fail a compliant delivery.
    The erased case is pinned by the scenario node above, which requires
    'public' for a body long enough to be erased.

    Two body lengths are used because the spec fixes no floor: whichever floor a
    delivery ships above 7 characters, one of the two parameters has a body too
    short to erase and therefore exercises the clause.  A delivery that erases
    even a 7-character body makes both parameters vacuous -- the one case this
    node cannot observe.
    """
    rc, text, payload = _pack(handoff_fixture, remote=True, fmt="json", session=session)
    assert rc == 0, f"handoff exited {rc}: {text[-1200:]}"
    assert isinstance(payload, dict), f"pack is not a JSON object: {text[:800]}"

    assert "privacy" in payload, (
        f"the pack has no top-level 'privacy' key: {sorted(payload)}\n{text[:1500]}"
    )
    entries = _memories(payload)
    ids = _ids(entries)
    assert ids == [PUBLIC_ID], (
        f"the pack must hold the public entry only, got {ids}\n{text[:1500]}"
    )
    assert PUBLIC_MARK in text, (
        f"the public entry body is missing from the pack\n{text[:2000]}"
    )

    if short_body in text:
        assert payload["privacy"] == "local-private", (
            f"the pack's top-level privacy is {payload['privacy']!r} while the "
            f"withheld body {short_body!r} is still in the pack; a withheld body "
            f"that could not be erased forces 'local-private'\n{text[:2000]}"
        )


# ---------------------------------------------------------------------------
# r6 T6 residue C3: a 'mem:<id>' citation older than the store's tail window
# ---------------------------------------------------------------------------
#
# Found by the independent acceptance author in r6 T6 (2026-12-07) on the
# development tip cd1839e2: the pack collects the 'mem:<id>' citations only
# from the last ~600 stored turns.  When the private entry is cited only
# before that window and the last turn quotes its body verbatim, the citation
# is never resolved, so the body is neither withheld nor erased: the JSON and
# Markdown packs carry it in clear, and the JSON 'privacy' is 'public' as soon
# as a public entry is cited in the window.  The spec has no window: 引用 =
# '会话 turn 文本中出现的 mem:<id> 记号', 擦除 covers '交接包所有字符串'.
# The same session shape with a short history (< 600 turns) is the guard: it
# passes on the tip and shows the probe is not vacuous.

TAIL_PRIVATE_ID = "m-tail-private"
TAIL_PUBLIC_ID = "m-tail-public"
TAIL_PUBLIC_BODY = "pltailpublicmarker9w public synthetic body for the tail probe"
#: The two sessions: the citation is ~640 turns back in the long one and ~100
#: turns back in the short (guard) one.
TAIL_LONG_SESSION = "pl-handoff-tail-long"
TAIL_SHORT_SESSION = "pl-handoff-tail-short"
TAIL_LONG_FILLER = 640
TAIL_SHORT_FILLER = 100
#: r7 T6: the two positions of ruling R1 -- 594 turns (citation inside the
#: 600-row tail) and 604 turns (citation just outside it).
TAIL_594_SESSION = "pl-handoff-tail-594"
TAIL_604_SESSION = "pl-handoff-tail-604"
TAIL_594_FILLER = 590
TAIL_604_FILLER = 600
#: Sessions of the beyond-the-window node: (session id, filler turns).
TAIL_EDGE = (
    (TAIL_594_SESSION, TAIL_594_FILLER),
    (TAIL_604_SESSION, TAIL_604_FILLER),
    (TAIL_LONG_SESSION, TAIL_LONG_FILLER),
)
TAIL_EDGE_SESSIONS = [sid for sid, _ in TAIL_EDGE]
#: Fragment length the leak check uses (the spec's erasure floor scenario).
TAIL_GRAM = 16


def _tail_word(i: int) -> str:
    """A three-letter alphabetic tag (no digits, so no part of a generated id)."""
    out = ""
    for _ in range(3):
        out += "abcdefghijklmnopqrstuvwxyz"[i % 26]
        i //= 26
    return out


#: The private body: 40 distinct words, far longer than any erasure floor.
TAIL_PRIVATE_BODY = " ".join(f"pt{_tail_word(i)}privword" for i in range(40))


def _tail_rows(session_id: str, filler: int) -> list[dict[str, Any]]:
    """Cite the private entry once at the start, then filler, then quote it.

    The last two turns quote the private body verbatim and cite the public
    entry, so the public entry is inside any tail window.
    """
    turns: list[tuple[str, str]] = [
        ("user", "start the privacy task"),
        ("assistant", f"the source is mem:{TAIL_PRIVATE_ID}"),
    ]
    turns += [
        ("user", f"filler {_tail_word(i)} question")
        if i % 2 == 0
        else ("assistant", f"filler {_tail_word(i)} answer")
        for i in range(filler)
    ]
    turns += [
        ("user", "quoted: " + TAIL_PRIVATE_BODY),
        ("assistant", f"ok, also see mem:{TAIL_PUBLIC_ID}"),
    ]
    rows: list[dict[str, Any]] = []
    prev: str | None = None
    for i, (role, text) in enumerate(turns):
        uid = f"{session_id}-u{i}"
        stamp = f"2026-02-01T{i // 3600:02d}:{(i // 60) % 60:02d}:{i % 60:02d}Z"
        message: dict[str, Any] = (
            {"role": "user", "content": text}
            if role == "user"
            else {"role": "assistant", "content": [{"type": "text", "text": text}]}
        )
        rows.append(
            {
                "sessionId": session_id,
                "uuid": uid,
                "parentUuid": prev,
                "timestamp": stamp,
                "type": role,
                "message": message,
            }
        )
        prev = uid
    return rows


@pytest.fixture(scope="module")
def tail_fixture(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    """A vault with one local-private and one public entry plus two long sessions."""
    base = tmp_path_factory.mktemp("handoff-tail")
    vault = S.init_vault(base / "vault")
    S.write_memory(vault, TAIL_PRIVATE_ID, TAIL_PRIVATE_BODY, privacy="local-private")
    S.write_memory(vault, TAIL_PUBLIC_ID, TAIL_PUBLIC_BODY, privacy="public")
    S.rebuild_index(vault)
    store = base / "store" / "conversations.sqlite"
    store.parent.mkdir(parents=True, exist_ok=True)
    _enable_sharing(vault, store)
    root = base / "claude-root"
    target = root / "projects" / "demo"
    target.mkdir(parents=True, exist_ok=True)
    for session_id, filler in (*TAIL_EDGE, (TAIL_SHORT_SESSION, TAIL_SHORT_FILLER)):
        rows = _tail_rows(session_id, filler)
        (target / f"{session_id}.jsonl").write_text(
            "\n".join(json.dumps(row) for row in rows) + "\n", encoding="utf-8"
        )
    index = S.run_cli("history", "index", "-r", vault, "--source", f"synthetic={root}")
    assert index.returncode == 0, f"history index failed: {index.stderr[-800:]}"
    ingest = S.run_cli("history", "ingest", AGENT, "-r", vault, "--db", store, "--path", root)
    assert ingest.returncode == 0, f"history ingest failed: {ingest.stderr[-800:]}"
    listing = S.run_cli("conversations", "list", "-r", vault, "--store", store, "--limit", "20")
    assert listing.returncode == 0, f"conversations list failed: {listing.stderr[-800:]}"
    for session_id in (*TAIL_EDGE_SESSIONS, TAIL_SHORT_SESSION):
        assert session_id in listing.stdout, (
            f"the synthetic session {session_id} is not in the store: {listing.stdout[-800:]}"
        )
    return {"vault": vault, "store": store, "root": root}


def _tail_pack(fixture: dict[str, Path], session: str, fmt: str) -> tuple[int, str, Any]:
    """'memfw handoff' under the remote clearance, two recent turns rendered."""
    proc = S.run_cli(
        "handoff",
        AGENT,
        session,
        "--format",
        fmt,
        "--no-git",
        "--no-save",
        "--recent",
        "2",
        "--root",
        fixture["vault"],
        "--store",
        fixture["store"],
        env={"MEMFW_MCP_CLEARANCE": S.REMOTE_CLEARANCE},
    )
    payload: Any = None
    if proc.returncode == 0 and proc.stdout.strip() and fmt == "json":
        payload = json.loads(proc.stdout)
    return proc.returncode, proc.stdout + proc.stderr, payload


def _private_fragments(text: str) -> list[str]:
    """Every >=16-character fragment of the private body that is in ``text``."""
    body = TAIL_PRIVATE_BODY
    grams = {body[i : i + TAIL_GRAM] for i in range(len(body) - TAIL_GRAM + 1)}
    found = {text[i : i + TAIL_GRAM] for i in range(len(text) - TAIL_GRAM + 1)}
    return sorted(found & grams)


def _check_tail_pack(rc: int, text: str, payload: Any, fmt: str) -> None:
    assert rc == 0, f"handoff exited {rc}: {text[-1200:]}"
    fragments = _private_fragments(text)
    assert not fragments, (
        f"the remote-clearance {fmt} pack carries {len(fragments)} fragment(s) of the "
        f"local-private body (>= {TAIL_GRAM} chars), e.g. {fragments[:3]}"
    )
    if fmt == "json":
        assert isinstance(payload, dict), f"pack is not a JSON object: {text[:800]}"
        assert "privacy" in payload, f"the pack has no top-level 'privacy': {sorted(payload)}"
        ids = _ids(_memories(payload))
        assert TAIL_PRIVATE_ID not in ids, f"the withheld entry is in 'memories': {ids}"


@pytest.mark.parametrize("fmt", ["json", "md"])
def test_handoff_pack_erases_a_private_body_cited_within_the_tail_window(
    tail_fixture: dict[str, Path], fmt: str
) -> None:
    """Guard for the r6 T6 C3 residue: passes on the development tip cd1839e2.

    No xfail: it shows the long-session node below is not vacuous.  Measured
    2026-12-07: it fails on the baseline d38d2951, whose handoff does not erase
    a withheld body quoted in a turn (the slice A behaviour this suite already
    de-marked as delivered).

    GIVEN 'm-tail-private'（'local-private'）与 'm-tail-public'（'public'）；会话
    开头引用 'mem:m-tail-private'，之后约 100 个 filler turn，最后一个 user
    turn 原样引用私有正文，最后一个 assistant turn 引用 'mem:m-tail-public'
    WHEN 'MEMFW_MCP_CLEARANCE=public,shared' 运行 'memfw handoff … --format
    <json|md> --no-git --recent 2'
    THEN 输出不含私有正文任何 >=16 字片段；json 的 'memories' 只含公开条目；
    md 里被引用的私有正文处出现 '[withheld]'
    """
    rc, text, payload = _tail_pack(tail_fixture, TAIL_SHORT_SESSION, fmt)
    _check_tail_pack(rc, text, payload, fmt)
    if fmt == "json":
        ids = _ids(_memories(payload))
        assert ids == [TAIL_PUBLIC_ID], f"the pack must hold the public entry only: {ids}"
        assert "pltailpublicmarker9w" in text, f"the public body is missing\n{text[:1500]}"
    else:
        # The Markdown pack renders no entry bodies; the erasure marker in the
        # quoted turn shows the probe is not vacuous.
        assert "[withheld]" in text, f"the quoted private body was not erased\n{text[:1500]}"


@pytest.mark.parametrize("session", TAIL_EDGE_SESSIONS)
@pytest.mark.parametrize("fmt", ["json", "md"])
def test_handoff_pack_erases_a_private_body_cited_before_the_tail_window(
    tail_fixture: dict[str, Path], fmt: str, session: str
) -> None:
    """Requirement: 交接包标明隐私并按 clearance 裁剪
    Scenario: 远程 clearance 下的交接包

    Supplementary node of the scenario above (r6 T6 residue C3): the citation
    is older than the store's tail window.

    GIVEN 同 guard，但开头的 'mem:m-tail-private' 之后有 590 / 600 / 640 个
    filler turn（共 594 / 604 / 644 turn；594 在 600 行尾窗内，604 与 644 在窗外）

    r7 T6 (2026-12-07): the strict xfail was removed -- every parameter passes
    on the development tip 5f9b1cf6, while the 604- and 644-turn sessions fail
    on the previous tip cd1839e2 (the 594-turn one passes there: inside the
    window).  The 594/604 pair pins the two positions the planner ruling R1
    names.
    WHEN 'MEMFW_MCP_CLEARANCE=public,shared' 运行 'memfw handoff … --format
    <json|md> --no-git --recent 2'
    THEN 输出不含私有正文任何 >=16 字片段；json 的 'memories' 不含私有条目；
    只要私有正文仍在 json 包里，顶层 'privacy' 不得为 'public'（要求原文：
    被扣正文没能完全擦除就 SHALL 为 'local-private'）。正文被完全擦除时，
    'privacy' 按收录条目取最严者（此处为 'public'），本节点不另作要求。
    """
    rc, text, payload = _tail_pack(tail_fixture, session, fmt)
    if fmt == "json" and _private_fragments(text):
        assert rc == 0, f"handoff exited {rc}: {text[-1200:]}"
        assert isinstance(payload, dict), f"pack is not a JSON object: {text[:800]}"
        assert payload.get("privacy") != "public", (
            f"the pack is 'public' although the private entry is cited in the "
            f"session and its body is quoted (privacy={payload.get('privacy')!r}, "
            f"memories={_ids(payload.get('memories') or [])})"
        )
    _check_tail_pack(rc, text, payload, fmt)

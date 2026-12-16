"""Build a handoff pack from one stored session.

:func:`build_pack` is the Python entry point; ``memfw handoff`` (``cli.py``)
wraps it. The ``system`` part is derived by code only: source facts, the
goal (the caller's task text, else the first user message), files touched
(edit-tool arguments per agent, :mod:`.tools_map`, plus read-only git state
when the work tree is known), the latest turns and the lineage. The optional
model part (:mod:`.summarize`) is built only when a spec is given.

Every text is redacted again on the way out (a value that still looks like a
secret is withheld). The pack is cut to ``max_bytes`` of its rendered form,
first dropping the system fields that only repeat ``model_summarized`` (that
part still holds them), then the oldest recent turns, then files touched
(and git state), then the model part, then the goal's tail, the lineage and
the source cwd and project; a pack that still does not fit is refused
(``pack_too_large``). The cut reserves every ``omitted_fields`` name. The
real list is written afterwards, and recent turns removed in this pass are
put back, newest first, while the rendered pack still fits.

The goal is the first user message that is the person's own words: turns
holding only harness-injected text (a ``<system-reminder>`` block) are skipped
(:func:`memfw.history.transcripts.goal_text`). When git state was asked for
but not taken, ``system.notes`` says why (for example a redacted stored cwd).
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from memfw.history.transcripts import WITHHELD, safe_text

from . import gitinfo, summarize, tools_map
from .schema import (
    DEFAULT_BYTES,
    DEFAULT_RECENT,
    EXIT_NOT_INDEXED,
    EXIT_USAGE,
    GOAL_BYTES,
    MAX_BYTES,
    MAX_CALLS_PER_TURN,
    MAX_FILES,
    MAX_RECENT,
    MIN_BYTES,
    MODEL_KEYS,
    NOTICE,
    OMITTED_FIELD_NAMES,
    REASONS,
    REDACTION_POLICY,
    SCHEMA,
    SYSTEM_LABEL,
    TURN_BYTES,
    listed_omissions,
    validate_pack,
)
from .source import StoredSession, load_session

CALL_SUMMARY_CHARS = 200
TALK_ROLES = ("user", "assistant")
REDACTED_MARK = "[REDACTED"
NOTE_GIT_REDACTED_CWD = "git_skipped: the stored cwd is redacted; pass --cwd for git state"
NOTE_GIT_UNAVAILABLE = "git_unavailable: the work tree is missing or not a git work tree"


class HandoffError(Exception):
    """A pack cannot be built; ``code`` is the CLI exit code, ``reason`` a short id."""

    def __init__(self, code: int, reason: str | None = None, message: str = "") -> None:
        self.code = code
        self.reason = reason or REASONS.get(code, "error")
        super().__init__(message or self.reason)


def trim_bytes(text: str, limit: int) -> str:
    """``text`` cut to at most ``limit`` UTF-8 bytes (an ellipsis marks a cut)."""

    data = text.encode("utf-8")
    if len(data) <= limit:
        return text
    if limit <= 3:
        return ""
    return data[: limit - 3].decode("utf-8", errors="ignore") + "…"


def _safe(text: str, limit_bytes: int) -> tuple[str, bool]:
    cleaned, withheld = safe_text(text)
    return (WITHHELD if withheld else trim_bytes(cleaned, limit_bytes)), withheld


def _goal(session: StoredSession, task_text: str | None) -> tuple[str, str]:
    if task_text is not None and task_text.strip():
        text, _ = _safe(task_text.strip(), GOAL_BYTES)
        return text, "task_file"
    if session.first_user.strip():
        text, _ = _safe(session.first_user.strip(), GOAL_BYTES)
        return text, "first_user_message"
    return "", "none"


def _calls(calls: list[dict[str, str]]) -> tuple[list[dict[str, str]], bool]:
    """``(calls, blanked)``. A secret-shaped name is dropped; a secret summary is emptied."""

    out = []
    blanked = False
    for call in calls[:MAX_CALLS_PER_TURN]:
        name, name_withheld = safe_text(call.get("name", ""), 64)
        summary, summary_withheld = safe_text(call.get("summary", ""), CALL_SUMMARY_CHARS)
        if name_withheld:
            blanked = True
            continue
        if summary_withheld:
            blanked = True
            summary = ""
        out.append({"name": name, "summary": summary})
    return out, blanked


def _recent(session: StoredSession, count: int, omitted: set[str]) -> list[dict[str, Any]]:
    """The last ``count`` user/assistant turns; tool turns in that window keep only calls.

    A withheld turn is kept with ``text`` empty (the marker is not returned).
    """

    talk = [index for index, turn in enumerate(session.tail) if turn.role in TALK_ROLES]
    if not talk:
        return []
    start = talk[-count] if len(talk) >= count else talk[0]
    out: list[dict[str, Any]] = []
    for turn in session.tail[start:]:
        if turn.role in TALK_ROLES:
            cleaned, secret = safe_text(turn.text) if turn.text else ("", False)
            withheld = secret or turn.withheld
            if withheld:
                text = ""
                calls: list[dict[str, str]] = []
                omitted.add("text")
                if turn.tool_calls:
                    omitted.add("tool_calls")
            else:
                text = trim_bytes(cleaned, TURN_BYTES)
                if text != cleaned:
                    omitted.add("text")
                calls, blanked = _calls(turn.tool_calls)
                if blanked:
                    omitted.add("tool_calls")
        elif turn.tool_calls and not turn.withheld:
            calls, blanked = _calls(turn.tool_calls)
            if blanked:
                omitted.add("tool_calls")
            text, withheld = "", False
        else:
            continue  # tool output and other roles: no text in the pack
        out.append(
            {
                "offset": turn.offset,
                "role": turn.role,
                "ts": turn.ts,
                "text": text,
                "withheld": withheld,
                "tool_calls": calls,
            }
        )
    return out


def _mirror_derived(pack: dict[str, Any]) -> None:
    """``files`` and ``evidence_refs`` stay equal to what the pack still holds.

    Refs are ``agent:session@offset`` for turns still in ``recent_turns``. No turn text.
    """

    system = pack["system"]
    source = pack["source"]
    system["files"] = list(system["files_touched"])
    system["evidence_refs"] = [
        f"{source['agent']}:{source['session_id']}@{turn['offset']}"
        for turn in system["recent_turns"]
    ]


def _source(session: StoredSession) -> dict[str, Any]:
    cwd, cwd_withheld = safe_text(session.cwd, 300)
    project, project_withheld = safe_text(session.project, 200)
    return {
        "agent": session.agent,
        "session_id": session.session_id,
        "origin": session.origin,
        "started_at": session.started_at,
        "updated_at": session.updated_at,
        "turns": session.turns,
        "withheld": session.withheld,
        "parser_version": session.parser_version,
        "cwd": "" if cwd_withheld else cwd,
        "project": "" if project_withheld else project,
    }


def check_max_bytes(value: int) -> int:
    if not MIN_BYTES <= int(value) <= MAX_BYTES:
        raise HandoffError(EXIT_USAGE, message=f"--max-bytes must be {MIN_BYTES}..{MAX_BYTES}")
    return int(value)


def build_pack(
    db: Path | str,
    agent: str,
    session_id: str,
    *,
    for_agent: str | None = None,
    max_bytes: int = DEFAULT_BYTES,
    recent: int = DEFAULT_RECENT,
    task_text: str | None = None,
    cwd: str | Path | None = None,
    git: bool = True,
    previous: list[dict[str, Any]] | None = None,
    summarize_spec: str | None = None,
    allow_cloud: bool = False,
    measure: Callable[[dict[str, Any]], int] | None = None,
    saved_as: str | None = None,
    loader: Callable[..., Any] | None = None,
    git_runner: Callable[..., Any] | None = None,
    text_rewrite: Callable[[str], str] | None = None,
    loaded_session: StoredSession | None = None,
) -> dict[str, Any]:
    """The pack for ``agent``/``session_id``; :class:`HandoffError` when there is none.

    ``measure`` is the size of the pack as it will be printed (default: the
    JSON form); the pack is cut until ``measure(pack) <= max_bytes``.
    """

    cap = check_max_bytes(max_bytes)
    if not 1 <= int(recent) <= MAX_RECENT:
        raise HandoffError(EXIT_USAGE, message=f"--recent must be 1..{MAX_RECENT}")
    name = tools_map.canonical_agent(agent)
    session = loaded_session if loaded_session is not None else load_session(db, name, session_id)
    if session is None:
        raise HandoffError(EXIT_NOT_INDEXED)
    if text_rewrite is not None:
        if task_text:
            task_text = text_rewrite(task_text)
        session.first_user = text_rewrite(session.first_user)
        for turn in session.tail:
            if turn.text:
                turn.text = text_rewrite(turn.text)
            for call in turn.tool_calls:
                call["name"] = text_rewrite(call.get("name", ""))
                call["summary"] = text_rewrite(call.get("summary", ""))
        for call in session.calls:
            call["name"] = text_rewrite(call.get("name", ""))
            call["summary"] = text_rewrite(call.get("summary", ""))
    goal, goal_source = _goal(session, task_text)
    work_tree = cwd if cwd is not None else (session.cwd or None)
    snapshot = None
    notes: list[str] = []
    if git and work_tree and REDACTED_MARK in str(work_tree):
        # The store redacted part of the path (a user name, say): it names no
        # real directory, so git is not run at all and the pack says why.
        notes.append(NOTE_GIT_REDACTED_CWD)
    elif git and work_tree:
        if git_runner is not None:
            snapshot = gitinfo.git_snapshot(work_tree, runner=git_runner)
        else:
            snapshot = gitinfo.git_snapshot(work_tree)
        if snapshot is None:
            notes.append(NOTE_GIT_UNAVAILABLE)
    omitted: set[str] = set()
    recent_turns = _recent(session, int(recent), omitted)
    pack: dict[str, Any] = {
        "schema": SCHEMA,
        "notice": NOTICE,
        "for_agent": tools_map.canonical_agent(for_agent) if for_agent else None,
        "source": _source(session),
        "system": {
            "label": SYSTEM_LABEL,
            "goal": goal,
            "goal_source": goal_source,
            "files_touched": tools_map.files_from_calls(name, session.calls, limit=MAX_FILES),
            "decisions": [],
            "open_questions": [],
            "constraints": [],
            "files": [],
            "next_step": "",
            "evidence_refs": [],
            "git": snapshot,
            "recent_turns": recent_turns,
            "lineage": {
                # Store schema v1 records no parent session; kept for forward compatibility.
                "parent_session_id": None,
                "previous_handoffs": list(previous or []),
            },
        },
        "truncated": False,
        "truncated_parts": [],
        "max_bytes": cap,
        "saved_as": saved_as,
        "redaction_policy": REDACTION_POLICY,
        # Widest list while cutting. fit() then writes the real list and puts
        # back any recent turn that only this reserve pushed out.
        "omitted_fields": list(OMITTED_FIELD_NAMES),
    }
    _mirror_derived(pack)
    if notes:
        pack["system"]["notes"] = notes  # optional field: present only when non-empty
    if summarize_spec is not None:
        talk = [
            {"role": turn["role"], "text": turn["text"]}
            for turn in recent_turns
            if turn["role"] in TALK_ROLES and turn["text"] and not turn["withheld"]
        ]
        pack["model_summarized"] = summarize.summarize(
            summarize_spec,
            goal=goal,
            turns=talk,
            allow_cloud=allow_cloud,
            loader=loader,
        )
        model = pack["model_summarized"]
        if model.get("status") == "ok":
            # Copies of lists already on the pack. Cleared again if fit drops the model part.
            pack["system"]["decisions"] = list(model.get("decisions") or [])
            pack["system"]["open_questions"] = list(model.get("open_questions") or [])
            nxt = [item for item in (model.get("next") or []) if item]
            pack["system"]["next_step"] = nxt[0] if nxt else ""
    fit(pack, cap, measure or json_size, omitted)
    pack["omitted_fields"] = listed_omissions(omitted)
    validate_pack(pack)
    return pack


def _put_back_recent_turns(
    pack: dict[str, Any],
    cap: int,
    measure: Callable[[dict[str, Any]], int],
    system: dict[str, Any],
    parts: list[str],
    dropped: set[str],
    evicted: list[dict[str, Any]],
) -> None:
    """Write the real omitted list, then restore newest evicted turns that fit.

    ``evicted`` is oldest-first, the order :func:`fit` popped them. Model-copy
    removal and every later cut stay. A fully restored turn list is no longer
    recorded as omitted.
    """

    def publish() -> None:
        pack["omitted_fields"] = listed_omissions(dropped)
        pack["truncated"] = bool(parts)

    publish()
    while evicted:
        system["recent_turns"].insert(0, evicted[-1])
        _mirror_derived(pack)
        undone = False
        index = 0
        if len(evicted) == 1 and "recent_turns" in parts:
            index = parts.index("recent_turns")
            del parts[index]
            dropped.discard("recent_turns")
            undone = True
        publish()
        if measure(pack) > cap:
            system["recent_turns"].pop(0)
            _mirror_derived(pack)
            if undone:
                parts.insert(index, "recent_turns")
                dropped.add("recent_turns")
            publish()
            break
        evicted.pop()


def _drop_model_copies(pack: dict[str, Any]) -> None:
    """Clear system fields that only repeat an ok model part. The model part stays.

    No truncated mark: the values are still on ``model_summarized``. A mismatch
    is left alone (those fields are not a copy).
    """

    model = pack.get("model_summarized")
    system = pack.get("system")
    if not isinstance(model, dict) or model.get("status") != "ok" or not isinstance(system, dict):
        return
    decisions = list(model.get("decisions") or [])
    questions = list(model.get("open_questions") or [])
    nxt = [item for item in (model.get("next") or []) if item]
    next_step = nxt[0] if nxt else ""
    if (
        system.get("decisions") != decisions
        or system.get("open_questions") != questions
        or system.get("next_step") != next_step
    ):
        return
    system["decisions"] = []
    system["open_questions"] = []
    system["next_step"] = ""


def fit(
    pack: dict[str, Any],
    cap: int,
    measure: Callable[[dict[str, Any]], int],
    omitted: set[str] | None = None,
) -> None:
    """Cut ``pack`` in place until ``measure(pack) <= cap``, recording what was cut.

    Order: system fields that only repeat an ok ``model_summarized`` (removed
    without a truncated mark; the model part still has them), oldest recent
    turns, files touched, git state, model part, goal, lineage, then the
    source cwd and project. The loop measures the widest ``omitted_fields``.
    After it stops, the real list is written and evicted recent turns are
    put back from newest to oldest until one more would exceed ``cap``.
    :class:`HandoffError` (``pack_too_large``) when even that is not enough.
    ``files`` and ``evidence_refs`` stay mirrored to whatever remains.
    """

    system = pack["system"]
    parts: list[str] = pack["truncated_parts"]
    dropped: set[str] = set() if omitted is None else omitted

    def over() -> bool:
        pack["truncated"] = True  # measured with the flag set, so clearing it never grows
        result = measure(pack) > cap
        pack["truncated"] = bool(parts)
        return result

    def mark(part: str) -> None:
        if part not in parts:
            parts.append(part)
        pack["truncated"] = True
        dropped.add(part)

    if over():
        # These three are copies of the model part. Dropping turns first would
        # lose recent_turns while the duplicate was still on the pack.
        _drop_model_copies(pack)

    evicted: list[dict[str, Any]] = []
    while over() and system["recent_turns"]:
        evicted.append(system["recent_turns"].pop(0))
        _mirror_derived(pack)
        mark("recent_turns")
    while over() and system["files_touched"]:
        system["files_touched"].pop()
        _mirror_derived(pack)
        mark("files_touched")
        dropped.add("files")
    if over() and system.get("git"):
        system["git"] = None
        mark("git")
    if over() and "model_summarized" in pack:
        del pack["model_summarized"]
        mark("model_summarized")
        # Those lists were copies of the model part; dropping it drops the copies too.
        if system.get("decisions"):
            system["decisions"] = []
            dropped.add("decisions")
        if system.get("open_questions"):
            system["open_questions"] = []
            dropped.add("open_questions")
        if system.get("next_step"):
            system["next_step"] = ""
            dropped.add("next_step")

    def shorten(holder: dict[str, Any], key: str, part: str) -> None:
        while over() and holder[key]:
            excess = measure(pack) - cap
            value = trim_bytes(holder[key], max(0, len(holder[key].encode()) - excess - 8))
            holder[key] = "" if len(value) <= 1 else value
            mark(part)

    shorten(system, "goal", "goal")
    while over() and system["lineage"]["previous_handoffs"]:
        system["lineage"]["previous_handoffs"].pop(0)
        mark("lineage")
    shorten(pack["source"], "cwd", "cwd")
    shorten(pack["source"], "project", "project")
    _put_back_recent_turns(pack, cap, measure, system, parts, dropped, evicted)
    if measure(pack) > cap:
        # Only fixed fields are left (ids, labels, file name): the cap is too small.
        raise HandoffError(EXIT_USAGE, "pack_too_large", f"the pack does not fit in {cap} bytes")


# -- rendering -------------------------------------------------------------------


def render_json(pack: dict[str, Any]) -> str:
    return json.dumps(pack, ensure_ascii=False, indent=2) + "\n"


_LINE_BREAK = re.compile(r"\s*[\r\n\u2028\u2029]+\s*")
_HEADING = re.compile(r"^(\s*)#", flags=re.M)
_BACKTICKS = re.compile(r"`+")


def _inline(value: Any) -> str:
    """One line of untrusted text: line breaks folded, so it cannot start a new block."""

    return _LINE_BREAK.sub(" ⏎ ", str(value or "")).strip()


def _quote(text: str) -> list[str]:
    """Untrusted multi-line text as a ``>`` quote, with line-leading ``#`` escaped.

    Every line of it starts with ``> ``, so it can never pose as a heading, a
    label or another part of the pack.
    """

    escaped = _HEADING.sub(lambda m: f"{m.group(1)}\\#", text)
    return [f"> {line}".rstrip() for line in escaped.splitlines() or [""]]


def _fence(lines: list[str]) -> list[str]:
    """``lines`` in a code fence longer than any backtick run inside them."""

    longest = max((len(m.group(0)) for line in lines for m in _BACKTICKS.finditer(line)), default=0)
    fence = "`" * max(3, longest + 1)
    return [fence, *lines, fence]


def render_markdown(pack: dict[str, Any]) -> str:
    """The pack as Markdown to paste into another agent.

    Values from the session (goal, turn text, tool calls, paths, git output,
    model items) are untrusted: multi-line text is quoted, single-line values
    are folded to one line, git output sits in a fence sized to its content.
    """

    source = pack["source"]
    system = pack["system"]
    lines = [
        f"> {pack['notice']}",
        "",
        f"# Handoff: {_inline(source['agent'])} session {_inline(source['session_id'])}",
        "",
    ]
    if pack.get("for_agent"):
        lines += [f"For: {_inline(pack['for_agent'])}", ""]
    lines += [
        system["label"],
        "",
        f"- origin: {_inline(source['origin']) or 'unknown'}; turns: {source['turns']}"
        f" (withheld {source['withheld']}); parser {_inline(source['parser_version']) or '?'}",
        f"- time: {_inline(source['started_at']) or '?'} .. {_inline(source['updated_at']) or '?'}",
    ]
    if source.get("cwd"):
        lines.append(f"- cwd: {_inline(source['cwd'])}")
    for note in system.get("notes") or ():
        lines.append(f"- note: {_inline(note)}")
    goal_title = "Goal (task text)" if system["goal_source"] == "task_file" else "Goal"
    lines += ["", f"## {goal_title}", "", *_quote(system["goal"] or "(no user message)"), ""]
    if system["files_touched"]:
        lines += [
            "## Files touched",
            "",
            *(f"- {_inline(item)}" for item in system["files_touched"]),
            "",
        ]
    git = system.get("git")
    if git:
        body = [_inline(line) for line in (*git["status"], "", *git["diff_stat"])]
        lines += ["## Git (read-only)", "", *_fence(body), ""]
    lineage = system["lineage"]
    if lineage["previous_handoffs"] or lineage["parent_session_id"]:
        lines += ["## Lineage", ""]
        if lineage["parent_session_id"]:
            lines.append(f"- parent session: {_inline(lineage['parent_session_id'])}")
        for item in lineage["previous_handoffs"]:
            lines.append(
                f"- handoff #{item['n']} for {_inline(item['for_agent']) or 'any'}"
                f" at {_inline(item['created_at'])}"
            )
        lines.append("")
    model = pack.get("model_summarized")
    if model:
        lines += ["## Summary", "", model["label"], ""]
        if model["status"] == "ok":
            for key in MODEL_KEYS:
                if model.get(key):
                    lines += [
                        f"### {key.replace('_', ' ')}",
                        "",
                        *(f"- {_inline(i)}" for i in model[key]),
                        "",
                    ]
        else:
            lines += [f"(dropped: {_inline(model.get('reason', 'invalid'))})", ""]
    lines += ["## Recent turns", ""]
    for turn in system["recent_turns"]:
        lines.append(
            f"**{_inline(turn['role'])}** @{turn['offset']} {_inline(turn['ts'])}".rstrip()
        )
        lines.append("")
        if turn["text"]:
            lines += [*_quote(turn["text"]), ""]
        for call in turn["tool_calls"]:
            name = _inline(call["name"]).replace("`", "'")
            lines.append(f"- tool `{name}`: {_inline(call['summary'])}".rstrip(": "))
        if turn["tool_calls"]:
            lines.append("")
    if pack.get("truncated"):
        lines.append(f"_(cut to {pack['max_bytes']} bytes: {', '.join(pack['truncated_parts'])})_")
    return "\n".join(lines).rstrip() + "\n"


def markdown_size(pack: dict[str, Any]) -> int:
    return len(render_markdown(pack).encode("utf-8"))


def json_size(pack: dict[str, Any]) -> int:
    return len(render_json(pack).encode("utf-8"))

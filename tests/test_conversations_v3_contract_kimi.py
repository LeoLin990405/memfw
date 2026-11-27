"""Conversations-v3 contract: a new format needs only a Reader (synthetic)."""

from __future__ import annotations

import json
from pathlib import Path

from memfw.conversations.adapter import SqliteStoreSource
from memfw.conversations.backends import parse_reply
from memfw.conversations.policy import SharePolicy
from memfw.conversations.share import ConversationShare
from memfw.history.conversations import ConversationStore
from memfw.history.sources import READERS, agent_names, get_reader
from memfw.history.sources.base import ConversationRecord, SessionLocator, StoreRoot


class LumenReader:
    """Deliberately small new-agent JSONL reader; no kernel changes."""

    agent = "lumen"
    default_roots = (".lumen/sessions",)

    def sessions(self, root: Path):
        for path in sorted(root.glob("*.jsonl")):
            with path.open(encoding="utf-8") as handle:
                header = json.loads(handle.readline())
            yield SessionLocator(
                agent=self.agent, path=path, key=path.name, session_id=header["id"]
            )

    def read(self, locator: SessionLocator, *, after: int = -1):
        with locator.path.open(encoding="utf-8") as handle:
            next(handle)
            for line in handle:
                item = json.loads(line)
                if item["seq"] <= after:
                    continue
                yield ConversationRecord(
                    agent=self.agent,
                    session_id=locator.session_id,
                    offset=item["seq"],
                    turn=item["turn"],
                    role=item["role"],
                    text=item["text"],
                    timestamp=item["ts"],
                    cwd="/synthetic/lumen-project",
                    project="lumen-project",
                    model="lumen-offline-v1",
                )


def test_thirteen_agent_formats_have_fifteen_registered_readers() -> None:
    """Verify the 15 conversations-v3 readers plus typeless (16 total).

    Per conversations-v3.md §1 L13 new agents register a Reader in READERS;
    per typeless-ingest-v1.md §1 L7, L16 adding typeless raises the count
    from 15 to 16.
    """
    expected = {
        "claude",
        "codex",
        "kimi",
        "grok",
        "cursor",
        "deepseek",
        "minimax",
        "glm",
        "stepfun",
        "opencode",
        "gemini",
        "antigravity",
        "qwen",
    }
    assert expected <= set(agent_names())
    assert {"kimi-desktop", "cursor-ide"} <= set(agent_names())
    assert "typeless" in set(agent_names())
    assert set(agent_names()) == expected | {"kimi-desktop", "cursor-ide", "typeless"}
    assert len(agent_names()) == 16


def test_new_agent_reader_flows_through_ingest_query_get_and_handoff(
    tmp_path: Path, monkeypatch
) -> None:
    reader = LumenReader()
    monkeypatch.setitem(READERS, reader.agent, reader)
    assert get_reader("lumen") is reader
    root = tmp_path / ".lumen" / "sessions"
    root.mkdir(parents=True)
    records = [
        {
            "seq": 37,
            "turn": 1,
            "role": "user",
            "text": "请复盘 lumen 的合成实验",
            "ts": "2026-11-20T08:00:00Z",
        },
        {
            "seq": 83,
            "turn": 2,
            "role": "assistant",
            "text": "已完成，没有 blocker",
            "ts": "2026-11-20T08:01:00Z",
        },
    ]
    (root / "session-lumen.jsonl").write_text(
        json.dumps({"id": "session-lumen"})
        + "\n"
        + "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in records),
        encoding="utf-8",
    )
    store = tmp_path / "conversations.sqlite"
    counts = ConversationStore(store).ingest(reader, [StoreRoot(root)])
    assert counts.sessions_read == 1
    assert counts.records_new == 2

    share = ConversationShare(SqliteStoreSource(store), SharePolicy(enabled=True), "claude")
    listed = share.list_sessions(app="lumen")
    assert len(listed["sessions"]) == 1
    assert listed["sessions"][0]["session_id"] == "session-lumen"
    hits = share.search("lumen", app="lumen")
    assert [hit["offset"] for hit in hits["results"]] == [37]
    got = share.get("session-lumen", app="lumen")
    assert [turn["index"] for turn in got["turns"]] == [0, 1]
    assert [turn["ref"] for turn in got["turns"]] == [
        "lumen:session-lumen@37",
        "lumen:session-lumen@83",
    ]

    pack = share.handoff("session-lumen", app="lumen", for_agent="codex")
    assert {"notice", "kind", "for_agent", "source", "system", "truncated"} <= set(pack)
    assert pack["kind"] == "handoff"
    assert pack["for_agent"] == "codex"
    assert {
        "label",
        "goal",
        "files_touched",
        "decisions",
        "open_questions",
        "recent_turns",
    } <= set(pack["system"])
    assert [turn["ref"] for turn in pack["system"]["recent_turns"]] == [
        "lumen:session-lumen@37",
        "lumen:session-lumen@83",
    ]


def test_conv_v2_summary_and_tags_have_stable_public_shape() -> None:
    reply = json.dumps(
        {
            "summary": "合成会话已完成接口验证。",
            "tags": {
                "task_type": "dev",
                "outcome": "done",
                "project": ["lumen-project"],
                "components": ["reader"],
                "intent": "验证新格式只加适配器",
            },
        },
        ensure_ascii=False,
    )
    parsed = parse_reply("session_summary", reply, prompt_version="conv-v2")
    assert parsed is not None
    assert parsed["summary"] == "合成会话已完成接口验证。"
    assert parsed["tags"]["task_type"] == "dev"
    assert parsed["tags"]["outcome"] == "done"
    assert parsed["tags"]["project"] == ["lumen-project"]
    assert parsed["tags"]["components"] == ["reader"]

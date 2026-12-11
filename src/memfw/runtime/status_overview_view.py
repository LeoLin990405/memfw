"""Render the already collected status frame as a human-readable view."""

from __future__ import annotations

from collections.abc import Iterator
from typing import IO, Any

from rich.console import Console
from rich.text import Text

_BLOCKS = (
    ("记忆", (
        ("memories", "记忆"), ("candidates", "候选"), ("tiers", "分层"), ("retrieval", "检索"),
    )),
    ("知识库", (("notes", "笔记"), ("catalog", "目录"))),
    ("模型处理", (("conversations", "会话"), ("cost", "费用"))),
)
_PLACEHOLDERS = {
    "absent": "（无数据）",
    "unknown": "（未知）",
    "not_probed": "（未探测，加 --probe）",
}


def _reasons(segment: dict[str, Any]) -> str:
    text = " ".join(segment["reasons"])
    data = segment.get("data")
    # The retrieval probe marks an adapter entry that cannot be loaded.
    if isinstance(data, dict) and data.get("error") == "config_error":
        text += "（配置错误）"
    return text


def _display(value: object) -> str:
    return "（未知）" if value is None else str(value)


def _values(**fields: object) -> str:
    return " · ".join(f"{label} {_display(value)}" for label, value in fields.items())


def _details(name: str, data: dict[str, Any]) -> Iterator[str]:
    if name == "memories":
        changes = data["changed_7d"]
        yield _values(
            条数=data["memories"], 近七天新增=changes["added"], 更新=changes["updated"],
            退休=changes["retired"], 冲突待决=data["conflicts_open"],
        )
    elif name == "candidates":
        yield _values(待审=data["pending_count"], 最旧天数=data["oldest_age_days"])
    elif name == "tiers":
        yield _values(热=data["hot_count"], 冷=data["cold_count"])
    elif name == "retrieval":
        yield _values(模式=data["mode"])
    elif name == "notes":
        index = data["index"]
        yield _values(
            条数=index["notes"], 章节=index["sections"],
            索引时间=index["last_indexed_at"], 待嵌入=index["pending_embeddings"],
        )
    elif name == "catalog":
        yield _values(对象=data["counts"].get("objects"))
    elif name == "conversations":
        for backend in data["backends"]:
            yield backend["id"]
            queue, runs, last = backend["queue"], backend["runs"], backend["last_run"]
            yield "  " + _values(
                待处理=queue["pending"], 运行中=queue["running"], 失败=queue["failed"],
            )
            yield "  " + _values(
                运行次数=runs["n"], 成功=runs["done"], 输出问题=runs["issues"],
                成功率=runs["success_rate"],
            )
            yield "  " + _values(完成时间=last["finished_at"], 状态=last["state"])
    elif name == "cost":
        for backend, windows in data["by_backend"].items():
            yield backend
            for label, period in (("今日", "today"), ("近七天", "last_7d")):
                usage = windows[period]
                yield f"  {label} " + _values(
                    输入token=usage["tokens_in"], 输出token=usage["tokens_out"],
                    cost_usd=usage["cost_usd"],
                )


def _actions(segments: dict[str, Any]) -> Iterator[tuple[str, str]]:
    for name, segment in segments.items():
        if segment["state"] == "error":
            yield f"{name} 出错：{' '.join(segment['reasons'])}", "memfw status --full --json"
    candidates = segments["candidates"].get("data", {})
    pending = candidates.get("pending_count", 0)
    if pending:
        age = _display(candidates["oldest_age_days"])
        yield f"候选 {pending} 条待审，最旧 {age} 天", "memfw candidates-review"
    worker = segments["conversations"].get("data", {})
    failed = worker.get("summary_failed", 0)
    if failed:
        yield f"会话摘要 {failed} 个失败", "memfw conversations status"
    share = worker.get("issue_rates", {}).get("truncated", {}).get("share", 0)
    if share >= 0.05:
        yield f"摘要截断率 {share}", "memfw conversations status"
    retrieval = segments["retrieval"]
    if retrieval["state"] == "degraded":
        yield f"检索降级：{_reasons(retrieval)}", "memfw status --full --probe"


def render_overview(
    overview: dict[str, Any], *, stream: IO[str], custom_root: bool, watch: bool = False,
) -> None:
    terminal = stream.isatty()
    console = Console(
        file=stream, force_terminal=terminal, color_system="auto" if terminal else None,
        highlight=False,
    )
    overall = overview["overall"]
    overview_line = " ".join((f"总体：{overall['state']}", *overall["reasons"]))
    output = Text(f"memfw status {overview['generated_at']}\n" if watch else "")
    output.append(overview_line, style="bold")
    segments = overview["segments"]
    for title, sections in _BLOCKS:
        output.append("\n" + title, style="bold")
        for name, label in sections:
            segment = segments[name]
            state, reasons = segment["state"], _reasons(segment)
            if state == "error":
                output.append(f"\n{label} 出错：{reasons}")
            elif state == "degraded":
                output.append(f"\n{label} 降级：{reasons}")
            elif state in _PLACEHOLDERS:
                output.append(f"\n{label} {_PLACEHOLDERS[state]}")
            if state in {"ok", "degraded"} and segment.get("data"):
                details = list(_details(name, segment["data"]))
                if details:
                    output.append(f"\n{label} " + "\n".join(details))
    output.append("\n需要你处理", style="bold")
    actions = list(_actions(segments))
    if not actions:
        output.append("\n（无）")
    suffix = " --root <root>" if custom_root else ""
    for message, command in actions:
        output.append(f"\n{message} → {command}{suffix}")
    console.print(output, soft_wrap=True)

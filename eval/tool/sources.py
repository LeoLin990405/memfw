"""Per-source split for the eval tool (contract ``source-split-report-v1``).

Three sources are reported apart: memory, notes, and conversations. An
aggregate hit rate can stay high while one source is down; this module keeps
that visible.

Two kinds of category are used, and they are not the same thing:

* A provider category comes from the provider (scope row or channel) name,
  through ``eval_source_category``. It drives ``availability``,
  ``source_statuses``, and ``candidate_count_total``. The eval tool's own
  channels ``memory``, ``bm25s`` and ``qdrant`` are the exception: each one
  searches the whole bank, so it counts for all three sources, and its
  candidates are split by id prefix.
* An item category comes from the id prefix, through
  ``gold_source_category``. It drives the rank metrics and
  ``hit_count_total``. Eval hits carry no provider list, so the contract's
  id-prefix fallback applies.

This file imports only the standard library. It does not import ``memfw`` or
any other ``eval`` module, so it can be loaded on its own. The output holds
counts, rates, provider names and status words only: no query text, question
id, hit id, or path.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any

EVAL_SOURCE_CATEGORIES = ("memory", "notes", "conversations")
AVAILABILITY = ("not_requested", "unavailable", "degraded", "ok")
SAMPLE_MIN = 20

_CONVERSATION_SOURCES = frozenset({"conversations", "conversation", "conv", "sessions", "session"})
_CONVERSATION_PREFIXES = (
    "conversations-",
    "conversations_",
    "conversation-",
    "conversation_",
    "conv-",
    "conv_",
)
_NOTE_SOURCES = frozenset({"notes", "note", "qmd-notes", "qmd_notes"})
_NOTE_PREFIXES = ("notes-", "notes_", "note-", "note_")
_NOTE_SUFFIXES = ("-notes", "_notes")
_MEMORY_SOURCES = frozenset(
    {
        "fts",
        "hybrid",
        "vector",
        "dense",
        "bm25",
        "bm25s",
        "qdrant",
        "qmd",
        "memory",
        "memories",
        "vault",
        "pageindex",
        "graphrag",
        "lightrag",
    }
)
_MEMORY_PREFIXES = ("memory-", "memory_", "memories-", "memories_", "fts-", "fts_")
_MEMORY_SUFFIXES = ("-memory", "_memory")

# Contract prefixes first, then the eval-bank-v1 prefixes (mem:, kh:, conv:).
_GOLD_PREFIXES = (
    ("memory:", "memory"),
    ("mem:", "memory"),
    ("note:", "notes"),
    ("kh:", "notes"),
    ("session:", "conversations"),
    ("anchor:", "conversations"),
    ("conv:", "conversations"),
)
_GOLD_FIELDS = ("gt_memory", "gt_notes", "gt_conversations")
# No dots or slashes (file names, paths) and no question-id shape.
_PROVIDER = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")
_QUESTION_ID = re.compile(r"^[a-z]+-[0-9]{4}$")
# The eval tool's own channels. Each one searches the whole bank: memory,
# notes, and conversations together.
_BANK_CHANNELS = frozenset({"memory", "bm25s", "qdrant"})
_STATUS = re.compile(r"^[a-z][a-z0-9_]{0,23}$")


def eval_source_category(source: str) -> str:
    """Same matrix as ``memfw.retrieval.health.source_category``."""

    norm = source.strip().lower() if isinstance(source, str) else ""
    if not norm:
        return "other"
    if norm in _CONVERSATION_SOURCES or norm.startswith(_CONVERSATION_PREFIXES):
        return "conversations"
    if norm in _NOTE_SOURCES or norm.startswith(_NOTE_PREFIXES) or norm.endswith(_NOTE_SUFFIXES):
        return "notes"
    if (
        norm in _MEMORY_SOURCES
        or norm.startswith(_MEMORY_PREFIXES)
        or norm.endswith(_MEMORY_SUFFIXES)
    ):
        return "memory"
    return "other"


def gold_source_category(gold_id: Any) -> str:
    """Category of one gold or hit id, by prefix."""

    if not isinstance(gold_id, str):
        return "other"
    for prefix, category in _GOLD_PREFIXES:
        if gold_id.startswith(prefix):
            return category
    return "other"


def extract_gold_by_source(question: Mapping[str, Any]) -> dict[str, list[str]]:
    """Group gold ids by category. Reads ``gold_ids`` and the bank's ``gt_*`` fields."""

    grouped: dict[str, list[str]] = {category: [] for category in EVAL_SOURCE_CATEGORIES}
    seen: set[str] = set()
    for field in ("gold_ids", *_GOLD_FIELDS):
        raw = question.get(field)
        if not isinstance(raw, (list, tuple)):
            continue
        for item in raw:
            if not isinstance(item, str) or not item or item in seen:
                continue
            seen.add(item)
            grouped.setdefault(gold_source_category(item), []).append(item)
    return grouped


def scope_breakdown(scope: Sequence[Any]) -> dict[str, dict[str, Any]]:
    """Per-category status from kernel-shaped scope rows.

    For well-formed rows this matches
    ``memfw.retrieval.health.source_breakdown_from_scope(scope)`` with no
    ``hits``. Unlike the kernel, a ``hit_count`` or ``candidate_count`` that
    is not a non-negative int raises ``ValueError("scope")`` instead of
    counting as 0 (contract 5.1 rejects such rows on the eval side).
    """

    rows = [_scope_row(row) for row in scope]
    return _breakdown([row for row in rows if row is not None])


def question_split(
    question: Mapping[str, Any],
    channels: Sequence[Mapping[str, Any]],
    fused: Sequence[Mapping[str, Any]],
) -> dict[str, dict[str, Any]]:
    """Per-category record for one question and one arm."""

    rows: list[dict[str, Any]] = []
    health: list[dict[str, dict[str, Any]]] = []
    for channel in channels:
        reported = normalize_health_by_source(channel.get("by_source"))
        if reported is not None:
            health.append(reported)
            continue
        if "scope" in channel:
            raw = channel["scope"]
            if not isinstance(raw, (list, tuple)):
                raise ValueError("scope")
            for item in raw:
                row = _scope_row(item)
                if row is not None:
                    rows.append(row)
            continue
        rows.extend(_channel_rows(channel))
    from_rows = _breakdown(rows)

    gold = extract_gold_by_source(question)
    refused = question.get("category") == "refusal" or bool(question.get("refusal"))
    ids = _unique([hit.get("id") for hit in fused if isinstance(hit, Mapping)])
    kept: Counter[str] = Counter(gold_source_category(item) for item in ids)
    raw_alternatives = question.get("gt_alternatives")
    if not isinstance(raw_alternatives, (list, tuple)):
        raw_alternatives = []
    alternatives = [item for item in raw_alternatives if isinstance(item, str)]

    categories = list(EVAL_SOURCE_CATEGORIES)
    if gold.get("other") or "other" in from_rows or any("other" in one for one in health):
        categories.append("other")

    out: dict[str, dict[str, Any]] = {}
    for category in categories:
        statuses = []
        providers: Counter[tuple[str, str]] = Counter()
        candidates = 0
        if category in from_rows and from_rows[category]["status"] != "not_requested":
            statuses.append(from_rows[category]["status"])
            candidates += from_rows[category]["candidate_count"]
        for row in rows:
            if row["category"] == category:
                providers[(row["source"], row["status"])] += 1
        for one in health:
            entry = one.get(category)
            if entry is None:
                continue
            statuses.append(entry["status"])
            candidates += entry["candidate_count"]
        record: dict[str, Any] = {
            "status": _combine(statuses),
            "providers": _provider_statuses(providers),
            "candidates": candidates,
            "kept": kept.get(category, 0),
        }
        record.update(_rank(ids, gold.get(category, []), alternatives, category, refused))
        out[category] = record
    return out


def summarize(
    arm_names: Sequence[str],
    per_arm: Mapping[str, Sequence[Mapping[str, Any]]],
) -> dict[str, dict[str, dict[str, Any]]]:
    """``summary["by_source"]``: category first, then arm name."""

    categories = list(EVAL_SOURCE_CATEGORIES)
    if any("other" in row["source_split"] for rows in per_arm.values() for row in rows):
        categories.append("other")
    report: dict[str, dict[str, dict[str, Any]]] = {}
    for category in categories:
        report[category] = {}
        for name in arm_names:
            splits = [row["source_split"].get(category) for row in per_arm[name]]
            report[category][name] = _entry([one for one in splits if one is not None])
    return report


def normalize_health_by_source(raw: Any) -> dict[str, dict[str, Any]] | None:
    """Keep status and counts from a ``retrieval_health["by_source"]`` block.

    Names and lists are dropped. Anything malformed returns ``None`` so the
    caller falls back to the channel itself.
    """

    if not isinstance(raw, Mapping) or not raw:
        return None
    out: dict[str, dict[str, Any]] = {}
    for category, entry in raw.items():
        if category not in (*EVAL_SOURCE_CATEGORIES, "other") or not isinstance(entry, Mapping):
            return None
        status = entry.get("status")
        if status not in AVAILABILITY:
            return None
        counts = {}
        for key in ("candidate_count", "hit_count"):
            value = entry.get(key, 0)
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                return None
            counts[key] = value
        out[str(category)] = {"status": status, **counts}
    if not set(EVAL_SOURCE_CATEGORIES) <= set(out):
        return None
    return out


def _entry(splits: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    scored = [one for one in splits if one["hit_strict"] is not None]
    n_gold = len(scored)
    statuses: dict[str, Counter[str]] = {}
    availability: Counter[str] = Counter()
    for one in splits:
        availability[one["status"]] += 1
        for provider, counts in one["providers"].items():
            statuses.setdefault(provider, Counter()).update(counts)
    return {
        "n_gold": n_gold,
        "status": "ok" if n_gold >= SAMPLE_MIN else "样本不足",
        "hit_at_10_strict": _mean(scored, "hit_strict"),
        "hit_at_10_loose": _mean(scored, "hit_loose"),
        "recall_at_5": _mean(scored, "recall_5"),
        "recall_at_10": _mean(scored, "recall_10"),
        "mrr": _mean(scored, "rr"),
        "hit_count_total": sum(int(one["kept"]) for one in splits),
        "candidate_count_total": sum(int(one["candidates"]) for one in splits),
        "source_statuses": {
            provider: dict(sorted(counts.items())) for provider, counts in sorted(statuses.items())
        },
        "availability": dict(sorted(availability.items())),
    }


def _rank(
    ids: Sequence[str],
    gold: Sequence[str],
    alternatives: Sequence[str],
    category: str,
    refused: bool,
) -> dict[str, Any]:
    if refused or not gold:
        return {
            "hit_strict": None,
            "hit_loose": None,
            "recall_5": None,
            "recall_10": None,
            "rr": None,
        }
    wanted = set(gold)
    # Same-category alternatives only: a note alternative never covers a memory miss.
    loose = wanted | {item for item in alternatives if gold_source_category(item) == category}
    top10 = ids[:10]
    rr = 0.0
    for rank, item in enumerate(ids, start=1):
        if item in wanted:
            rr = 1.0 / rank
            break
    return {
        "hit_strict": 1.0 if any(item in wanted for item in top10) else 0.0,
        "hit_loose": 1.0 if any(item in loose for item in top10) else 0.0,
        "recall_5": len(wanted & set(ids[:5])) / len(wanted),
        "recall_10": len(wanted & set(top10)) / len(wanted),
        "rr": rr,
    }


def _scope_row(row: Any) -> dict[str, Any] | None:
    source = _field(row, "source", "")
    name = source.strip() if isinstance(source, str) else ""
    if not name:
        return None
    status = _field(row, "status", "error")
    status = status if isinstance(status, str) and status else "error"
    reason = _field(row, "reason", "")
    reason = reason if isinstance(reason, str) else ""
    counts = {}
    for key in ("candidate_count", "hit_count"):
        value = _field(row, key, 0)
        if value is None and not isinstance(row, Mapping):
            # Contract 5.1: an attribute row counts a None value as absent.
            # A mapping that carries the key with None is rejected below.
            value = 0
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError("scope")
        counts[key] = value
    return {
        "source": name,
        "category": eval_source_category(name),
        "status": status,
        "degraded": status != "ok" or reason == "fallback_forced",
        **counts,
    }


def _channel_rows(channel: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Rows for a channel with no scope, named after the channel."""

    raw_name = channel.get("name")
    # A missing, empty or non-string name stays empty here so that
    # ``_provider_statuses`` records it as ``invalid`` (contract 6).
    name = raw_name.strip() if isinstance(raw_name, str) else ""
    hits = [hit for hit in channel.get("hits") or [] if isinstance(hit, Mapping)]
    reasons = [channel.get("reason")]
    extra = channel.get("reasons")
    if isinstance(extra, list):
        reasons.extend(extra)
    flagged = any(isinstance(item, str) and item for item in reasons)
    status = "unavailable" if flagged and not hits else "ok"
    if name in _BANK_CHANNELS:
        per_category = Counter(gold_source_category(hit.get("id")) for hit in hits)
        categories = list(EVAL_SOURCE_CATEGORIES)
        if per_category.get("other"):
            categories.append("other")
    else:
        per_category = Counter({eval_source_category(name): len(hits)})
        categories = [eval_source_category(name)]
    return [
        {
            "source": name,
            "category": category,
            "status": status,
            # A channel that answered with a reason is degraded but still ok.
            "degraded": flagged,
            "candidate_count": per_category.get(category, 0),
            "hit_count": 0,
        }
        for category in categories
    ]


def _breakdown(rows: Sequence[Mapping[str, Any]]) -> dict[str, dict[str, Any]]:
    grouped: dict[str, list[Mapping[str, Any]]] = {cat: [] for cat in EVAL_SOURCE_CATEGORIES}
    for row in rows:
        grouped.setdefault(row["category"], []).append(row)
    out: dict[str, dict[str, Any]] = {}
    for category, entries in grouped.items():
        if category == "other" and not entries:
            continue
        sources: list[str] = []
        ok_sources: list[str] = []
        degraded_sources: list[str] = []
        for row in entries:
            name = row["source"]
            if name not in sources:
                sources.append(name)
            if row["status"] == "ok" and name not in ok_sources:
                ok_sources.append(name)
            if row["degraded"] and name not in degraded_sources:
                degraded_sources.append(name)
        if not entries:
            status = "not_requested"
        elif not ok_sources:
            status = "unavailable"
        elif degraded_sources:
            status = "degraded"
        else:
            status = "ok"
        out[category] = {
            "status": status,
            "sources": sources,
            "ok_sources": ok_sources,
            "degraded_sources": degraded_sources,
            "candidate_count": sum(int(row["candidate_count"]) for row in entries),
            "hit_count": sum(int(row["hit_count"]) for row in entries),
        }
    return out


def _combine(statuses: Sequence[str]) -> str:
    live = [status for status in statuses if status != "not_requested"]
    if not live:
        return "not_requested"
    if all(status == "unavailable" for status in live):
        return "unavailable"
    if all(status == "ok" for status in live):
        return "ok"
    return "degraded"


def _provider_statuses(counter: Counter[tuple[str, str]]) -> dict[str, dict[str, int]]:
    out: dict[str, dict[str, int]] = {}
    for (provider, status), count in counter.items():
        safe = _PROVIDER.fullmatch(provider) and not _QUESTION_ID.fullmatch(provider)
        provider = provider if safe else "invalid"
        status = status if _STATUS.fullmatch(status) else "invalid"
        bucket = out.setdefault(provider, {})
        bucket[status] = bucket.get(status, 0) + count
    return out


def _field(row: Any, name: str, default: Any) -> Any:
    if isinstance(row, Mapping):
        return row.get(name, default)
    return getattr(row, name, default)


def _unique(items: Sequence[Any]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        if isinstance(item, str) and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _mean(rows: Sequence[Mapping[str, Any]], key: str) -> float | None:
    if not rows:
        return None
    return sum(float(row[key]) for row in rows) / len(rows)


__all__ = [
    "AVAILABILITY",
    "EVAL_SOURCE_CATEGORIES",
    "eval_source_category",
    "extract_gold_by_source",
    "gold_source_category",
    "normalize_health_by_source",
    "question_split",
    "scope_breakdown",
    "summarize",
]

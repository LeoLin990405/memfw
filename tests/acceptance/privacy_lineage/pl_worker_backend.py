"""Local deterministic ModelBackend for the privacy-lineage acceptance suite.

The suite is black box: it drives the public `memfw conversations worker`
CLI only.  The spec scenario "会话 worker 生成带标记的候选" needs a worker run
whose `memory_claims` reply is fully controlled by the test, so this module
implements the *public* port contract the worker documents for custom
backends (`--backend module:factory`, see `docs/conversations-share.md`
"Worker"):

- `ModelBackend` with `name`, `local = True` (no cloud switch, no
  network), `tasks` and `prompt_version = "conv-v1"`;
- `run(task, data, *, max_tokens) -> ModelReply` answering exactly one JSON
  object per accepted task and raising for any task outside `tasks`;
- token counts non-negative integers; input data never mutated;
- `factory()` builds one instance (the worker calls it once per run).

Why the suite needs its own backend at all: the built-in `extractive`
backend proposes no memory claim (the public docs say it extracts no facts),
so it is not a write entry point and can never stage a candidate that a
tombstone marker could be attached to.  A deterministic local backend lets
the suite stage a candidate whose body is known byte for byte -- which is
exactly what the tombstone scenario needs -- without any network access and
without depending on a hosted model.

The deterministic behaviour the tests rely on: whatever assistant `text`
turns the backend saw in its `chunk_summary` input, its `memory_claims`
reply returns the last one verbatim as the single claim
(`{"claims": ["<text>"]}`).  The worker verifies claims against the
session and refuses claims that copy 40+ characters of the transcript, so
the conversation body the scenario uses is short (<= 30 characters) by
design.

The `ModelReply` constructor fields and the per-task reply JSON shapes are
not pinned by the public docs; they are validated here the black-box way:
the public contract checker `memfw.ports.testing.check_model_backend`
accepts this backend (a dedicated test asserts it), and the worker's own run
report plus the staged candidate prove that the `{"claims": ["..."]}`
conv-v1 memory_claims reply stages a candidate (the suite's positive
control test asserts it).  If the port changes, the contract test and the
positive control fail loudly.

The module is imported by the `memfw` subprocess (`module:factory`); the
tests put this directory on the subprocess `PYTHONPATH`.  It imports
`memfw.ports.models` for `ModelReply` -- the public port module, not any
implementation detail -- so the reply type identity always matches what the
worker checks.
"""

from __future__ import annotations

import json
from typing import Any

from memfw.ports.models import ModelReply

#: The tasks the worker sends under conv-v1 (`docs/conversations-share.md`:
#: chunk_summary -> session_summary -> memory_claims -> episode).
_TASKS = ("chunk_summary", "session_summary", "memory_claims", "episode")


class PlWorkerBackend:
    """Deterministic local backend: memory_claims echoes the session text."""

    name = "privacylineage-local"
    local = True
    tasks = _TASKS
    prompt_version = "conv-v1"

    def __init__(self) -> None:
        self._assistant_texts: list[str] = []

    def _reply(self, payload: dict[str, Any]) -> ModelReply:
        return ModelReply(
            json.dumps(payload, ensure_ascii=False),
            tokens_in=1,
            tokens_out=1,
            finish_reason="stop",
        )

    def run(self, task: Any, data: Any, *, max_tokens: int) -> ModelReply:
        del max_tokens  # local backend; budgets are irrelevant
        name = str(task)
        if name not in self.tasks:
            raise ValueError(f"privacylineage-local: task {task!r} outside {self.tasks}")
        if name == "chunk_summary":
            turns = (data or {}).get("turns") or []
            for turn in turns:
                if (
                    isinstance(turn, dict)
                    and turn.get("role") == "assistant"
                    and isinstance(turn.get("text"), str)
                    and turn["text"]
                ):
                    self._assistant_texts.append(turn["text"])
            return self._reply({"summary": "ok"})
        if name == "session_summary":
            return self._reply({"summary": "ok"})
        if name == "memory_claims":
            claims = [self._assistant_texts[-1]] if self._assistant_texts else []
            return self._reply({"claims": claims})
        # "episode": the worker only queues episodes; answer an empty queue.
        return self._reply({"episodes": []})


def factory() -> PlWorkerBackend:
    """Public factory the worker imports as --backend pl_worker_backend:factory."""
    return PlWorkerBackend()

"""Local deterministic ``ModelBackend`` for the risk-matrix acceptance suite.

The suite is black-box: it drives the public ``memfw conversations worker``
CLI only.  Spec scenario "同内容经会话 worker 重写被标记" (R3) needs a worker
run whose ``memory_claims`` reply is fully controlled by the test, so this
module implements the *public* port contract the worker documents for custom
backends (``--backend module:factory``):

- ``ModelBackend`` with ``name``, ``local = True`` (no cloud switch, no
  network), ``tasks`` and ``prompt_version = "conv-v1"``;
- ``run(task, data, *, max_tokens) -> ModelReply`` answering exactly one JSON
  object per accepted task and raising for any task outside ``tasks``;
- token counts non-negative integers; input data never mutated;
- ``factory()`` builds one instance (the worker calls it once per run).

What the docs pin down (``docs/conversations-share.md`` "Worker"): the task
order ``chunk_summary`` -> ``session_summary`` -> ``memory_claims`` ->
``episode``; claims are verified against the session, must not copy 40+
characters of the transcript, and are staged under
``_candidates/dream/conv-*/``; a non-``local`` backend needs
``conversations.cloud: true`` + ``--allow-cloud`` (this backend is local).
The ``ModelReply`` constructor fields and the per-task reply JSON shapes are
NOT documented publicly; they are validated here the black-box way: the
public contract checker ``memfw.ports.testing.check_model_backend`` accepts
this backend (a dedicated test asserts it), and the worker's own run report
proves the ``{"claims": ["..."]}`` conv-v1 memory_claims reply stages a
candidate whose ``reason`` is the claim text (the suite's positive-control
test asserts it).  These two facts are recorded in the report's assumption
list; if the port changes, the contract test and the positive control fail
loudly.

The deterministic behaviour the tests rely on: whatever assistant ``text``
turns the backend saw in its ``chunk_summary`` input, its ``memory_claims``
reply returns the last one verbatim as the single claim
(``{"claims": ["<text>"]}``).  The worker refuses claims that copy 40+
characters of the transcript, so the conversation body used in the R3
scenario is short by design.

The module is imported by the ``memfw`` subprocess (``module:factory``); the
tests put this directory on the subprocess ``PYTHONPATH``.  It imports
``memfw.ports.models`` for ``ModelReply`` -- the public port module, not any
implementation detail -- so the reply type identity always matches what the
worker checks.
"""

from __future__ import annotations

import json
from typing import Any

from memfw.ports.models import ModelReply

#: The tasks the worker sends under conv-v1 (``docs/conversations-share.md``:
#: chunk_summary -> session_summary -> memory_claims -> episode).
_TASKS = ("chunk_summary", "session_summary", "memory_claims", "episode")


class RiskBackend:
    """Deterministic local backend: memory_claims echoes the session text."""

    name = "riskmatrix-local"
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
            raise ValueError(f"riskmatrix-local: task {task!r} outside {self.tasks}")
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


def factory() -> RiskBackend:
    """Public factory the worker imports as ``--backend risk_backend:factory``."""
    return RiskBackend()

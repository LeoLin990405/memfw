"""LLM Wiki: cited, reviewable wiki entries derived from the Markdown vault.

The vault's memories stay the only authority. A wiki entry is a verbatim
extract of one memory section that went through ``stage`` -> ``check`` ->
``approve``; entries are Markdown files under ``<vault>/wiki/``, and the
search index is derived data that can be deleted and rebuilt. Nothing here
imports a model, an embedder or a network client.
"""

from __future__ import annotations

from .intake import WikiError, approve, check, stage
from .job_builder import DEFAULT_CLEARANCE, WikiCandidate, WikiJobPlan, build_jobs
from .provider import WikiRecallProvider, factory
from .store import WikiEntry, WikiStore

__all__ = [
    "DEFAULT_CLEARANCE",
    "WikiCandidate",
    "WikiEntry",
    "WikiError",
    "WikiJobPlan",
    "WikiRecallProvider",
    "WikiStore",
    "approve",
    "build_jobs",
    "check",
    "factory",
    "stage",
]

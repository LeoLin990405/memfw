<div align="center">

<img src="docs/assets/banner.svg" alt="memfw banner" width="100%">

# memfw

**A local long-term memory engine for AI agents that you can read, diff and trust.**

[**简体中文**](README.zh-CN.md) · **English**

<a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue?style=flat-square" alt="License: Apache-2.0"></a>
<a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+"></a>
<a href="https://github.com/LeoLin990405/memfw/releases/tag/v0.8.0"><img src="https://img.shields.io/badge/release-v0.8.0-2563EB?style=flat-square" alt="Release v0.8.0"></a>
<a href="#mcp-interface"><img src="https://img.shields.io/badge/MCP-15_tools_(%2B5_opt--in)-8B5CF6?style=flat-square" alt="15 MCP tools, 5 more opt-in"></a>
<a href="#optional-adapters"><img src="https://img.shields.io/badge/adapters-12_(off_by_default)-64748B?style=flat-square" alt="12 adapters, off by default"></a>

</div>

## Contents

- [Overview](#overview)
- [Features](#features)
- [Project status](#project-status)
- [Installation](#installation)
- [Quick start](#quick-start)
- [Core concepts](#core-concepts)
- [MCP interface](#mcp-interface)
- [Configuration](#configuration)
- [Architecture](#architecture)
- [Optional adapters](#optional-adapters)
- [Privacy and security](#privacy-and-security)
- [Testing and evaluation](#testing-and-evaluation)
- [Releases and roadmap](#releases-and-roadmap)
- [Documentation](#documentation)
- [Development](#development)
- [Contributing](#contributing)
- [Acknowledgements](#acknowledgements)
- [License](#license)

## Overview

memfw gives AI agents a long-term memory that lives on your machine as plain files. It does
three jobs:

1. **Keeps memories as files.** Every memory is a Markdown file in a vault folder. Every change
   is appended to a hash-linked event log, and search runs on an index you can delete and
   rebuild at any time.
2. **Collects what agents said.** It reads the session stores of 16 agent CLIs and apps into one
   local, redacted conversation store, so an agent that the sharing rules allow can search, read
   and continue another agent's work.
3. **Turns that into better memory, carefully.** "Dream" passes check memories against the
   transcripts and propose confirmations, corrections, merges, lessons and skill drafts. They
   only stage candidates; a person decides what enters the vault.

Agents use memfw through a local MCP server (`memfw-mcp`); people use the `memfw` CLI.

```
agent CLIs / apps ──readers──► conversation store (local, redacted)
        │                              │
        │ MCP                          ├─► conversations worker ─► summaries, episodes
        ▼                              ├─► handoff packs (continue in another agent)
     memfw-mcp ──► Runtime ──► vault ◄─┴─► dream (candidates only)
                    │            ├─ memories/*.md          (source of truth)
                    │            ├─ attachments/*.md       (records; originals live outside)
                    │            ├─ events.jsonl           (hash-linked audit log)
                    │            └─ index.sqlite3          (FTS5; rebuildable)
                    │
                    ├─ default search: fts / hybrid / vector on that index
                    └─ opt-in recall kernel
                          ├─ built-in providers (FTS, conversations)
                          └─ adapters, off until configured (bm25s, Qdrant, QMD, remote, …)
```

## Features

- **Markdown is the authority.** Memories are files you can read, edit and diff. SQLite indexes
  are derived projections and can be rebuilt.
- **Audit trail.** A hash-linked JSONL event chain records every state change;
  `memfw log verify` proves it is intact.
- **Verify-first writes.** Agents propose candidates; a write gate checks them; a person applies
  them. Model-inferred content stays marked as inference.
- **One conversation store for every agent.** Readers for 16 agents, redaction on the way in and
  out, per-app sharing rules and opt-out.
- **Handoff.** A pack that lets another agent continue a session.
- **Recall that degrades visibly.** Search replies and full context packs carry
  `retrieval_health`, so an empty or partial answer says why.
- **Context packs.** `memory_context` returns a token-budgeted pack with slots, a version key and
  overflow ids.
- **Catalog and admission.** One admission rule set for privacy, tenant and lifecycle, shared by
  every read path that opts in.
- **Attachments as evidence.** PDFs, images, audio and video stay outside the vault; the vault
  keeps a record, and a screenshot never counts as more than an observation.
- **Layered core, swappable ports.** 13 port contracts with swap drills; optional adapters plug
  in through a port and never into the vault.
- **Local-first.** The core calls no model and needs no network. Anything that could reach a
  cloud service is off by default and needs an explicit switch.

## Project status

| | |
|---|---|
| Latest release | **v0.8.0**, 2026-12-01 ([release notes](https://github.com/LeoLin990405/memfw/releases/tag/v0.8.0), [changelog](CHANGELOG.md#080--2026-12-01)) |
| Also released that day | v0.6.0 (recall kernel and adapters), v0.7.0 (catalog, admission and write path) |
| Distribution | Source and locally built wheels. Not published to PyPI. |
| Supported Python | 3.11 and newer. CI runs on 3.11; the suite is also run on 3.14. |
| Vault format | `vault.yaml` `schema_version: 1`, unchanged since 0.2.0. See the [upgrade notes](CHANGELOG.md). |
| Next | 0.8.1 is in development. It is a fix release; see [Releases and roadmap](#releases-and-roadmap). |

**Known issues in v0.8.0**

- **Chinese queries on the trigram FTS path.** When SQLite builds the index with the `trigram`
  tokenizer, `memfw search` and MCP `memory_search` (`fts`, and `hybrid` without an embedder)
  do not segment Chinese query text. Chinese questions therefore match less often than on
  `memfw index search`, which segments with jieba. This behaviour predates 0.8.0 and is
  unchanged by it. A fix is planned for 0.8.1. Until then, use `memfw index search` for Chinese
  text. An embedder-backed `hybrid` search was not part of the release comparison. It falls back
  to the same FTS path when the embedding gate, a recoverable error or an empty result stops it;
  an embedder fingerprint mismatch (`embedder_mismatch`) stops the search with no FTS fallback.
- **Two local packages must be installed by hand.** The root package does not declare
  `memfw-catalog-contract` and `memfw-catalog` as dependencies. The CLI imports
  `memfw_catalog_contract` at start-up, so without it `memfw --version` fails with
  `ModuleNotFoundError`; the catalog commands import `memfw_catalog` when they run. The
  installation steps below install both, as CI does.
- **Timing-sensitive tests.** A few tests assert wall-clock limits. On slow or busy machines they
  can fail without a code defect. CI deselects exactly ten such nodes, and they are run on their
  own.
- **Evaluation scope.** The release gates did not include a live evaluation against a production
  memory service. See [Testing and evaluation](#testing-and-evaluation).

## Installation

**Requirements:** Python 3.11+, and [uv](https://docs.astral.sh/uv/) (recommended).

```sh
git clone https://github.com/LeoLin990405/memfw.git
cd memfw
git checkout v0.8.0
uv venv .venv && uv sync --frozen --extra dev
uv pip install -e ./packages/memfw-catalog-contract -e ./packages/memfw-catalog
. .venv/bin/activate
memfw --version          # memfw 0.8.0
```

Without uv: `python -m venv .venv && . .venv/bin/activate && pip install -e '.[dev]'
./packages/memfw-catalog-contract ./packages/memfw-catalog` (the same command CI uses).

This installs two commands: `memfw` (the CLI) and `memfw-mcp` (the stdio MCP server).
`memfw --help` groups the commands into Daily, Approval, Ops and Export panels.

Optional adapters and the standalone packages are separate wheels under `packages/`. Build one
with `uv build --wheel --package NAME`. `memfw-adapter-remote` is not a workspace member, so build
it by path: `uv build --wheel ./packages/adapters/memfw-adapter-remote`. See
[Optional adapters](#optional-adapters).

## Quick start

Create a vault, add a memory and search it:

```sh
memfw init ./demo-vault
memfw add --root ./demo-vault \
  --id note-1 --title 'Local demo' --body 'The greenhouse sensor reports 18 degrees.'
memfw index rebuild --root ./demo-vault
memfw index search greenhouse --root ./demo-vault
memfw log verify --root ./demo-vault
```

Connect an MCP client. Name the app with `--app` (or `MEMFW_APP`) so the conversation-sharing
rules apply to it:

```json
{
  "mcpServers": {
    "memfw": {
      "command": "memfw-mcp",
      "args": ["--root", "/path/to/your/vault", "--app", "claude"]
    }
  }
}
```

For Claude Code: `claude mcp add memfw -- memfw-mcp --root /path/to/vault --app claude`. Codex,
Cursor, Gemini, Kimi, Grok, OpenCode and others run the same server command and arguments with
their own `--app` name; how to register it differs per client. See
[`docs/conversations-share.md`](docs/conversations-share.md).

## Core concepts

| Concept | In one line | Details |
|---|---|---|
| Vault | A folder of Markdown memories plus `vault.yaml` and `events.jsonl` | [User guide: vault layout](docs/user-guide.md#️-vault-layout) |
| Event log | Append-only, hash-linked record of every change | [User guide: memory commands](docs/user-guide.md#-memory-commands) |
| Index | FTS5 (and optional vector) projection, rebuilt from the vault | [`docs/retrieval-architecture.md`](docs/retrieval-architecture.md) |
| Candidates | Agent writes land in `_candidates/`; a person applies them | [User guide: privacy and permissions](docs/user-guide.md#-privacy-and-permissions) |
| Conversation store | Redacted transcripts from 16 agents, shared by rule | [User guide: conversation store](docs/user-guide.md#-conversation-store-every-agent-one-place) |
| Handoff | A pack that lets another agent continue a session | [`docs/handoff.md`](docs/handoff.md) |
| Dream | Offline, verify-first consolidation that only stages proposals | [`docs/dream.md`](docs/dream.md) |
| Recall kernel | Bounded recall across built-in providers and configured adapters | [`docs/ports-and-recall.md`](docs/ports-and-recall.md) |
| Context pack | A token-budgeted, versioned set of slots for an agent's context | [`docs/ports-and-recall.md`](docs/ports-and-recall.md) §4 |
| Catalog | One SQLite catalog and one admission rule set over memories and notes | [`contracts/`](contracts) |
| Attachments | Records in the vault; originals and text proxies outside it | [`docs/attachments.md`](docs/attachments.md) |

The full walkthrough of commands and options is in the [user guide](docs/user-guide.md).

## MCP interface

`memfw-mcp --root VAULT --app NAME` serves one vault over stdio. Agents cannot add or edit memory
content: `memory_remember` only stages a candidate under `_candidates/remember/`, and a person
applies it. Retrieval has mechanical side effects by default: a `memory_search` hit (`hybrid`, `vector` or `two_stage` mode) on a cold or
stub memory warms it (the memory file's tier is rewritten and a tier event is appended), and
access events are logged. `MEMFW_RECORD_ACCESS=0` turns both off.

**Default tools (15)**

| Group | Tools |
|---|---|
| Memory | `memory_search`, `memory_get`, `memory_remember`, `memory_related`, `memory_context`, `memory_status` |
| Transcript index | `history_list`, `history_search`, `history_read` |
| Conversation store | `conversations_search`, `conversations_list`, `conversations_get`, `conversations_handoff` |
| Dream | `dream_run`, `dream_list` |

**Opt-in tools (5)**, each listed only when its switch is on:

| Tool | Switch |
|---|---|
| `memory_used` | `runtime.usage.enabled: true` in `vault.yaml`, or `MEMFW_USAGE_SIGNAL=1` |
| `attachment_search`, `attachment_get` | `mcp.attachments: true` |
| `memory_cited_by` | `MEMFW_KNOWLEDGE_LINKS=1` |
| `card_read` | `MEMFW_KNOWLEDGE_CARDS=1` |

**Resources:** `memfw://context/core`, `memfw://context/handoff` and `memfw://context/topics`,
plus `memfw://context/current` with `runtime.context.current: true`.

Every `memory_search` reply, every full `memory_context` v=2 pack and every
`conversations_search` reply carries a `retrieval_health` object. The `v=1` reply and the short
v=2 `unchanged: true` reply do not. Reason codes are listed in
[`docs/retrieval-health.md`](docs/retrieval-health.md). Tool parameters are described in the
[user guide](docs/user-guide.md#-mcp-tools).

## Configuration

memfw reads `vault.yaml` in the vault root and a small set of environment variables. Everything
optional is off by default.

| Setting | Effect |
|---|---|
| `runtime.recall.adapters` | Turns on recall adapters for `two_stage` recall |
| `runtime.context.current` | Adds the `current` context slot and resource |
| `runtime.usage.enabled` | Lists `memory_used` and records usage outside the vault |
| `runtime.embedding.allow_remote` | Allows a non-loopback embedding endpoint |
| `mcp.attachments` | Lists the attachment tools |
| `conversation_share`, `conversation_optout` | Which apps may read which conversations |
| `conversations.cloud` | Allows the non-local conversation backend named in `vault.yaml`. A non-local `--backend` given on the command line also needs `--allow-cloud` |
| `MEMFW_APP` | The calling app's name (same as `--app`) |
| `MEMFW_MCP_CLEARANCE` | Limits MCP reads to the given privacy levels, e.g. `public,shared` |
| `MEMFW_EMBEDDING_URL` | Embedding endpoint for `hybrid` and `vector` search |
| `MEMFW_RECORD_ACCESS=0` | Turns off retrieval side effects (access events and hit warming). Tools such as `memory_remember` still stage candidates |

Details and the remaining keys: [user guide](docs/user-guide.md) and
[`docs/ports-and-recall.md`](docs/ports-and-recall.md).

## Architecture

memfw is split into layers that may only depend downward. CI enforces the rule.

| Layer | Contents |
|---|---|
| `L0-ports` | `memfw.ports`: port protocols, value types and the contract kit (standard library only) |
| `L2` kernel | models, storage, the event log, policies, ontology, and the `Repository` facade |
| `L1` projections | `index`, `notes`, `history`, `related`, `retrieval`, … (rebuilt from the vault) |
| `L3` capabilities | `recall`, `context`, `capture`, `conversations`, `dream`, `handoff`, `okf`, … |
| `L4-runtime` | `memfw.runtime`, the composition root |
| `L5-interface` | the CLI and the MCP server |

- `tests/test_architecture_layers.py` fails the build on an upward import, a cycle or an
  unclassified module.
- `memfw.ports.PORT_VERSIONS` lists 13 ports. Most have two or more implementations that pass the
  same contract check (`tests/test_swap_drills.py`).
- Packages under `packages/` (`memfw-ports`, `memfw-recall`, `memfw-catalog`,
  `memfw-catalog-contract`, `memfw-pipeline`, `memfw-wiki-gate` and the adapters) build as
  standalone wheels. CI builds and installs 17 of them outside the source tree (the six above and
  11 of the 12 adapters) and runs a smoke test on 15; `memfw-catalog` and
  `memfw-catalog-contract` are installed but have no smoke entry. `memfw-adapter-remote` is not
  in that job.

More: [`docs/architecture.md`](docs/architecture.md) and the
[user guide](docs/user-guide.md#-architecture-layers-and-ports).

## Optional adapters

Adapters are separate packages under `packages/adapters/`. memfw has no hard dependency on them:
an adapter is imported only when it is configured, and each one is off until then. A recall adapter that is down or slow is reported as degraded,
and FTS still answers. Deriver outputs reach the vault only as reviewed candidates.

| Adapter | Port | Purpose |
|---|---|---|
| `memfw-adapter-bm25s` | `RecallProvider` | In-process BM25 ranking with jieba |
| `memfw-adapter-qdrant` | `RecallProvider` | Semantic recall over a Qdrant service |
| `memfw-adapter-qmd` | `RecallProvider` | Recall over QMD memory projections and notes |
| `memfw-adapter-pageindex` | `RecallProvider` | Tree search over long documents |
| `memfw-adapter-remote` | `RecallProvider` | References from a configured remote endpoint |
| `memfw-adapter-deepseek` | `ModelBackend` | Conversation summaries and tags (cloud; explicit opt-in) |
| `memfw-adapter-ocr` | proxy producer | Text proxies for PDF and image attachments via a local engine |
| `memfw-adapter-langextract` | `Deriver` | Grounded entities and relations |
| `memfw-adapter-lightrag` | `Deriver` | Graph derivation through an operator-run LightRAG server |
| `memfw-adapter-graphrag` | `Deriver` | Offline GraphRAG graph and report batch |
| `memfw-adapter-wikigen` | `Deriver` | Cited wiki-page candidates through a local model |
| `memfw-adapter-tailnet` | `Ingestor` | Host-inventory candidates from `tailscale status --json` |

Versions, privacy rules and setup: [user guide](docs/user-guide.md#-optional-adapters),
[`docs/COMPONENTS.md`](docs/COMPONENTS.md) and each package's `README.md`.

## Privacy and security

- **Local by default.** The vault, indexes and conversation store stay on your machine. Model and
  cloud hooks are off unless switched on explicitly.
- **Privacy levels.** A memory may be `public`, `shared` or `local-private`. Readers act on the
  strictest of the field, privacy tags and `sensitivity`. An unknown value is never admitted.
  Clearances are opt-in on every exit (MCP, HTTP, OKF export, notes).
- **Redaction.** Transcripts are redacted on the way in and again on every read, handoff and
  candidate. A turn that looks like it holds a secret is withheld, never stored as text.
- **Model endpoints.** A non-loopback embedding endpoint receives only `public` / `shared`
  memories and notes and no query text, so `hybrid` / `vector` search answers from FTS
  (`semantic_query_withheld`). A non-loopback notes reranker or query rewriter is skipped. Opt in
  with `MEMFW_EMBEDDING_ALLOW_REMOTE=1`, `runtime.embedding.allow_remote: true` or
  `--allow-remote`. **Exception:** `code index` / `code search --embedding-url` send source code
  and queries as given; point them only at a loopback service.
- **Private storage.** The conversation store, worker state and handoff store default to
  `~/.local/share/memfw/` with `0700` directories and `0600` files. For these stores, locations
  inside a git work tree, the vault or a synced folder are refused.
- **Human gate.** `permissions: propose_then_confirm` is the default: agents propose, a person
  applies.
- **Fail closed.** Under the `strict` policy, unknown or conflicting privacy tags never widen
  access.

Full rules: [user guide](docs/user-guide.md#-privacy-and-permissions). To report a security
problem, open a GitHub issue without exploit details and ask for a private contact.

## Testing and evaluation

### Release gates for v0.8.0

| Gate | Result |
|---|---|
| GitHub Actions `checks`, pull request run on `f6d5a6a5` (Ubuntu, CPython 3.11.18) | 17,009 passed, 73 skipped, 28 xfailed, 15 xpassed, 0 failed. Ten timing-sensitive nodes are deselected in CI and run separately. |
| Static checks in the same run | `ruff`: all checks passed. `mypy`: no issues in `src` (304 files), `memfw-pipeline` (10) and `memfw-wiki-gate` (7). |
| GitHub Actions `standalone-wheels` | Passed: 17 packages (six core packages and 11 adapters) are built and installed as their own wheels outside the source tree; 15 of them run a smoke test (the two catalog packages are installed only). `memfw-adapter-remote` is not in this job. |
| Push workflow on the same commit | Passed on a failed-job-only retry. The first attempt hit one timing threshold (1.034 s against 1.0 s); thresholds were not changed. |
| Self-hosted Gitea preflight, run ID 316 (three Linux shards, quality, standalone, macOS) | Passed all six jobs on the latest attempt. The first macOS attempt reported FTS and timing mismatches that passed on an unchanged retry. No Windows job ran. |
| Acceptance suites | 14 suites under [`tests/acceptance/`](tests/acceptance), each with a manifest of its files. Authorship is audited per change; the 0.8.0 eval-tool suite (`eval_tool_080`) did not pass its independence audit and is recorded as a gap. |

### Evaluation

- **Private paired comparison** (run after release; aggregate numbers only, no questions or
  per-question results are published). On a 36-question private bank, `memfw index search` on
  v0.8.0 had the same reciprocal rank as v0.5.0 on every question (hit@10 34/36,
  MRR@10 0.795). `memfw search` in `fts` mode reached 28/36, which is the Chinese-query issue
  listed under [Known issues](#project-status). Live evaluation against a production memory
  service was not run.
- **Public banks.** `eval/banks/public-v1` (105 development queries) is the public benchmark used
  during development. Earlier measurements and their limits are in
  [`docs/testing/`](docs/testing) and [`docs/evaluation.md`](docs/evaluation.md).
- **Bounded research results.** The retention and consolidation studies on LoCoMo found no
  significant overall differences between policies (one exploratory per-category result is
  reported separately). They are reported as bounded negative results, not
  as quality claims; see [`docs/evaluation.md`](docs/evaluation.md).

How to run the suite yourself is under [Development](#development).

## Releases and roadmap

| Version | Date | Highlights |
|---|---|---|
| **0.8.0** | 2026-12-01 | Optional all-term FTS fallback, llama.cpp and TEI reranking backends (off by default), embedder fingerprint checks, evaluation tooling |
| 0.7.0 | 2026-12-01 | Catalog contract and catalog packages, one admission path, memory–knowledge links, write-gate wiring, dictation-history ingest |
| 0.6.0 | 2026-12-01 | Bounded recall kernel, unified recall adapters, note chunking, conversations v3, dream v0, searchable memory, Qdrant and remote recall |
| 0.5.1 | 2026-11-22 | Session cards, handoff continuation keys, `conversations get --around` (not tagged) |
| 0.5.0 | 2026-11-20 | Stage pipeline, LLM Wiki contracts, `retrieval_health` on search and context replies |
| 0.4.0 | 2026-11-18 | Attachments, typed-edge graph, `memfw-http/3`, the first adapters |
| 0.3.0 | 2026-11-17 | Layered core with ports, context packs v2, privacy levels |
| 0.2.0 | 2026-11-15 | Notes, transcript index, conversation store, handoff, dream, OKF export |
| 0.1.0 | 2026-11-04 | First standalone core |

Every release is described in [`CHANGELOG.md`](CHANGELOG.md), with upgrade notes. Test records
per release are in [`docs/testing/`](docs/testing).

**Roadmap.**

- **0.8.1** (in development) is a fix release. It wires the notes gateway into the MCP server,
  fixes Chinese query segmentation on the trigram path, and closes the issues found while
  integrating the 0.8.0 line.
- **After 0.8.x** the project moves to maintenance and hardening: stability, measured real-world
  effect, documentation, and architecture decision records. New capabilities arrive as optional
  adapters behind the existing ports.

## Documentation

| Document | Covers |
|---|---|
| [`docs/user-guide.md`](docs/user-guide.md) | Commands, conversation store, handoff, dream, MCP tools, privacy, upgrades, federation, adapters |
| [`docs/architecture.md`](docs/architecture.md) | Package layers, import guards, the composition root |
| [`docs/ports-and-recall.md`](docs/ports-and-recall.md) | Port contracts, recall coordinator, context packs, writing an adapter |
| [`docs/retrieval-architecture.md`](docs/retrieval-architecture.md), [`docs/retrieval-health.md`](docs/retrieval-health.md) | Retrieval design and the `retrieval_health` codes |
| [`docs/conversations-share.md`](docs/conversations-share.md), [`docs/history.md`](docs/history.md), [`docs/handoff.md`](docs/handoff.md) | Conversation store, transcript index, handoff |
| [`docs/dream.md`](docs/dream.md), [`docs/epistemic-and-experience.md`](docs/epistemic-and-experience.md) | Consolidation, epistemic types and the write gate |
| [`docs/attachments.md`](docs/attachments.md), [`docs/attachment-proxies.md`](docs/attachment-proxies.md) | Attachments and text proxies |
| [`docs/COMPONENTS.md`](docs/COMPONENTS.md) and `docs/adapter-*.md` | Components and adapters |
| [`docs/evaluation.md`](docs/evaluation.md), [`docs/testing/`](docs/testing) | Evaluation evidence and test records |
| [`contracts/`](contracts) | Versioned behaviour contracts |
| [`CHANGELOG.md`](CHANGELOG.md) | Release history and upgrade notes |

## Development

```sh
uv sync --frozen --extra dev
uv pip install -e ./packages/memfw-catalog-contract -e ./packages/memfw-catalog
.venv/bin/python -m pytest -q
.venv/bin/python -m ruff check src/memfw tests
.venv/bin/python -m mypy src
```

- Run the suite **serially**. `pytest-xdist` causes false failures in timing-sensitive tests.
- Clear proxy variables (`HTTP_PROXY`, `HTTPS_PROXY`) before running it; several tests start
  loopback services.
- Tests use synthetic data only. The repository holds no real transcripts, memories or personal
  data.
- `MEMFW_STANDALONE_WHEELS=1` also builds, installs and smoke-tests the standalone wheels
  (needs `uv`).

The source layout is described in the [user guide](docs/user-guide.md#-architecture-layers-and-ports).

## Contributing

Issues and pull requests are welcome. Before opening a pull request:

1. run `pytest -q`, `ruff check src/memfw tests` and `mypy src`;
2. do not include personal data, credentials, private notes, real transcripts or real memories;
3. keep evaluation claims bounded, and link the report or artifact that supports them.

A pull request is merged only after every CI check passes.

## Acknowledgements

memfw builds on [SQLite FTS5](https://www.sqlite.org/fts5.html), the
[Model Context Protocol](https://modelcontextprotocol.io/), [pydantic](https://github.com/pydantic/pydantic),
[PyYAML](https://github.com/yaml/pyyaml), [Typer](https://github.com/fastapi/typer),
[zstandard](https://github.com/indygreg/python-zstandard), [filelock](https://github.com/tox-dev/filelock),
[jieba](https://github.com/fxsjy/jieba) and [sqlite-vec](https://github.com/asg017/sqlite-vec).
The adapters integrate [bm25s](https://github.com/xhluca/bm25s), [Qdrant](https://github.com/qdrant/qdrant),
[QMD](https://github.com/tobi/qmd), [PageIndex](https://github.com/VectifyAI/PageIndex),
[LangExtract](https://github.com/google/langextract), [LightRAG](https://github.com/HKUDS/LightRAG),
[GraphRAG](https://github.com/microsoft/graphrag), [Ollama](https://github.com/ollama/ollama),
the [DeepSeek API](https://api-docs.deepseek.com/) and [Tailscale](https://tailscale.com/).
The evaluation uses [LoCoMo](https://github.com/snap-research/locomo) and compares against
[Mem0](https://github.com/mem0ai/mem0) as a baseline only; memfw contains no Mem0 code.
`memfw okf export` writes the [Open Knowledge Format](https://github.com/GoogleCloudPlatform/open-knowledge-format)
(format only; no OKF code).

## License

Licensed under the [Apache License 2.0](LICENSE). The Traditional-to-Simplified character map in
`src/memfw/ontology/t2s.py` is derived from [OpenCC](https://github.com/BYVoid/OpenCC)
(Apache-2.0); see [`NOTICE`](NOTICE). Third-party license texts are in [`licenses/`](licenses).

<div align="center">

<img src="docs/assets/banner.svg" alt="memfw banner" width="100%">

# memfw

**A local long-term memory engine for AI agents that you can read, diff and trust.**

[**简体中文**](README.zh-CN.md) · **English**

<a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue?style=flat-square" alt="License: Apache-2.0"></a>
<a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+"></a>
<a href="https://github.com/LeoLin990405/memfw/releases/tag/v0.8.0"><img src="https://img.shields.io/badge/release-v0.8.0-2563EB?style=flat-square" alt="Release v0.8.0"></a>

</div>

memfw gives AI agents a long-term memory that lives on your machine as plain files.

- **Memories are Markdown files** in a vault folder. Every change is appended to a hash-linked
  event log; search runs on an index you can delete and rebuild.
- **One conversation store for every agent.** It reads the session stores of 16 agent CLIs and
  apps into one local, redacted store, so one agent can search and continue another's work.
- **Agents propose, people decide.** Agent writes and "dream" consolidation only stage
  candidates; a person applies them.

Agents use memfw through a local MCP server (`memfw-mcp`); people use the `memfw` CLI. The core
calls no model and needs no network; anything that could reach a cloud service is off by default.

## Install

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/). memfw is not on PyPI.

```sh
git clone https://github.com/LeoLin990405/memfw.git && cd memfw
git checkout v0.8.0
uv venv .venv && uv sync --frozen --extra dev
uv pip install -e ./packages/memfw-catalog-contract -e ./packages/memfw-catalog
. .venv/bin/activate
memfw --version          # memfw 0.8.0
```

The second `uv pip install` line is required: the CLI imports these two local packages at
start-up, and the root package does not declare them.

## Quick start

```sh
memfw init ./demo-vault
memfw add --root ./demo-vault --id note-1 --title 'Local demo' \
  --body 'The greenhouse sensor reports 18 degrees.'
memfw index rebuild --root ./demo-vault
memfw index search greenhouse --root ./demo-vault
memfw log verify --root ./demo-vault
```

Connect an MCP client, naming the app with `--app` so the conversation-sharing rules apply:

```json
{ "mcpServers": { "memfw": {
    "command": "memfw-mcp",
    "args": ["--root", "/path/to/your/vault", "--app", "claude"] } } }
```

For Claude Code: `claude mcp add memfw -- memfw-mcp --root /path/to/vault --app claude`. Other
clients run the same command with their own `--app` name.

The MCP server lists 15 tools by default (memory, transcript index, conversation store, dream)
and 5 more behind switches. Agents cannot edit memory directly: `memory_remember` only stages a
candidate. Retrieval logs access events and can warm a cold memory; `MEMFW_RECORD_ACCESS=0`
turns that off. Search and context replies carry `retrieval_health`, so a partial answer says why.

## Status

Latest release: **v0.8.0** (2026-12-01). 0.8.1, a fix release, is in development.

Known issues in v0.8.0:

- **Chinese queries on the trigram FTS path** match less often, because the query text is not
  segmented. Use `memfw index search` for Chinese text until 0.8.1.
- **Timing-sensitive tests** can fail on slow machines without a code defect; CI runs ten such
  nodes separately.

## Testing

| Gate (v0.8.0) | Result |
|---|---|
| GitHub Actions `checks` (Ubuntu, CPython 3.11) | 17,009 passed, 0 failed; `ruff` and `mypy` clean |
| `standalone-wheels` | 17 packages built and installed as their own wheels |
| Self-hosted preflight (Linux shards, quality, standalone, macOS) | All six jobs passed |
| Acceptance suites | 14 suites under [`tests/acceptance/`](tests/acceptance) |

On a 36-question private bank (aggregates only), `memfw index search` scored hit@10 34/36 and
MRR@10 0.795, the same as v0.5.0 on every question. Full records: [`docs/testing/`](docs/testing)
and [`docs/evaluation.md`](docs/evaluation.md).

## Documentation

- [User guide](docs/user-guide.md): commands, MCP tools, configuration, privacy, adapters
- [Architecture](docs/architecture.md) and [ports and recall](docs/ports-and-recall.md)
- [Conversation store](docs/conversations-share.md), [handoff](docs/handoff.md), [dream](docs/dream.md)
- [Changelog](CHANGELOG.md), with upgrade notes for every release

## Development

```sh
.venv/bin/python -m pytest -q          # run serially; clear HTTP_PROXY / HTTPS_PROXY first
.venv/bin/python -m ruff check src/memfw tests
.venv/bin/python -m mypy src
```

Tests use synthetic data only. Pull requests are welcome; they are merged only after every CI
check passes, and must not include personal data, credentials or real transcripts.

## License

[Apache License 2.0](LICENSE). The Traditional-to-Simplified character map in
`src/memfw/ontology/t2s.py` is derived from [OpenCC](https://github.com/BYVoid/OpenCC); see
[`NOTICE`](NOTICE) and [`licenses/`](licenses).

memfw builds on [SQLite FTS5](https://www.sqlite.org/fts5.html), the
[Model Context Protocol](https://modelcontextprotocol.io/), pydantic, PyYAML, Typer, zstandard,
filelock, [jieba](https://github.com/fxsjy/jieba) and sqlite-vec. Optional adapters integrate
bm25s, Qdrant, QMD, PageIndex, LangExtract, LightRAG, GraphRAG, Ollama, the DeepSeek API and
Tailscale. The evaluation uses [LoCoMo](https://github.com/snap-research/locomo) and compares
against [Mem0](https://github.com/mem0ai/mem0) as a baseline only; memfw contains no Mem0 code.
`memfw okf export` writes the Open Knowledge Format (format only; no OKF code).

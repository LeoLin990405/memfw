<div align="center">

<img src="docs/assets/banner.svg" alt="memfw banner" width="100%">

# memfw

**给 AI agent 一份放在本机的长期记忆：看得懂、能 diff、信得过。**

**简体中文** · [**English**](README.md)

<a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue?style=flat-square" alt="许可证：Apache-2.0"></a>
<a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+"></a>
<a href="https://github.com/LeoLin990405/memfw/releases/tag/v0.8.0"><img src="https://img.shields.io/badge/release-v0.8.0-2563EB?style=flat-square" alt="发布版 v0.8.0"></a>

</div>

memfw 给 AI agent 一份长期记忆，以普通文件的形式放在你自己的机器上。

- **记忆就是 Markdown 文件**，放在一个 vault 目录里。每次改动都追加进哈希链事件日志；检索用的索引随时可以删掉重建。
- **所有 agent 共用一个会话库。** 它读取 16 个 agent CLI 和应用的会话记录，汇进一个本地、脱敏的会话库，一个 agent 可以搜索并接着做另一个 agent 的工作。
- **agent 只提议，人来决定。** agent 的写入和「做梦」（dream）整理都只产生候选，由人应用。

agent 通过本地 MCP 服务（`memfw-mcp`）使用 memfw，人用 `memfw` 命令行。内核不调用任何模型、不需要联网；凡是可能连到云服务的功能都默认关闭。

## 安装

需要 Python 3.11+ 和 [uv](https://docs.astral.sh/uv/)。memfw 没有发布到 PyPI。

```sh
git clone https://github.com/LeoLin990405/memfw.git && cd memfw
git checkout v0.8.0
uv venv .venv && uv sync --frozen --extra dev
uv pip install -e ./packages/memfw-catalog-contract -e ./packages/memfw-catalog
. .venv/bin/activate
memfw --version          # memfw 0.8.0
```

第二条 `uv pip install` 不能省：命令行启动时会导入这两个本地包，而根包没有声明它们。

## 快速上手

```sh
memfw init ./demo-vault
memfw add --root ./demo-vault --id note-1 --title 'Local demo' \
  --body 'The greenhouse sensor reports 18 degrees.'
memfw index rebuild --root ./demo-vault
memfw index search greenhouse --root ./demo-vault
memfw log verify --root ./demo-vault
```

接入 MCP 客户端时用 `--app` 写明应用名，会话共享规则才会对它生效：

```json
{ "mcpServers": { "memfw": {
    "command": "memfw-mcp",
    "args": ["--root", "/path/to/your/vault", "--app", "claude"] } } }
```

Claude Code：`claude mcp add memfw -- memfw-mcp --root /path/to/vault --app claude`。其他客户端运行同一个命令，换成各自的 `--app` 名。

MCP 服务默认提供 15 个工具（记忆、对话记录索引、会话库、做梦），另有 5 个要打开开关才出现。agent 不能直接改记忆：`memory_remember` 只暂存候选。检索会记录访问事件，也可能让冷记忆升温；设 `MEMFW_RECORD_ACCESS=0` 可以关掉。检索和上下文响应都带 `retrieval_health`，结果不完整时会说明原因。

## 状态

最新版本：**v0.8.0**（2026-12-01）。修复版本 0.8.1 开发中。

v0.8.0 的已知问题：

- **trigram FTS 路径上的中文问句**命中率偏低，因为问句没有分词。0.8.1 之前，中文内容请用 `memfw index search`。
- **对时间敏感的测试**在慢机器上可能失败，但不代表代码有缺陷；CI 把 10 个这样的节点单独跑。

## 测试

| 门禁（v0.8.0） | 结果 |
|---|---|
| GitHub Actions `checks`（Ubuntu、CPython 3.11） | 17,009 passed、0 failed；`ruff`、`mypy` 无问题 |
| `standalone-wheels` | 17 个包各自构建成 wheel 并安装 |
| 自建预检（Linux 分片、质量、独立包、macOS） | 六个任务全部通过 |
| 验收套件 | [`tests/acceptance/`](tests/acceptance) 下 14 套 |

在 36 题的私有题库上（只公开汇总），`memfw index search` 的 hit@10 是 34/36、MRR@10 是 0.795，每道题都和 v0.5.0 相同。完整记录见 [`docs/testing/`](docs/testing) 和 [`docs/evaluation.md`](docs/evaluation.md)。

## 文档

- [用户指南](docs/user-guide.zh-CN.md)：命令、MCP 工具、配置、隐私、适配器
- [架构](docs/architecture.md)和[端口与召回](docs/ports-and-recall.md)
- [会话库](docs/conversations-share.md)、[交接](docs/handoff.md)、[做梦](docs/dream.md)
- [更新日志](CHANGELOG.md)，每个版本都附升级说明

## 开发

```sh
.venv/bin/python -m pytest -q          # 串行跑；先清掉 HTTP_PROXY / HTTPS_PROXY
.venv/bin/python -m ruff check src/memfw tests
.venv/bin/python -m mypy src
```

测试只用合成数据。欢迎提交 PR：所有 CI 检查通过后才会合并，PR 里不能包含个人数据、凭据或真实对话记录。

## 许可证

[Apache License 2.0](LICENSE)。`src/memfw/ontology/t2s.py` 里的繁简字符映射源自 [OpenCC](https://github.com/BYVoid/OpenCC)，见 [`NOTICE`](NOTICE) 和 [`licenses/`](licenses)。

memfw 构建在 [SQLite FTS5](https://www.sqlite.org/fts5.html)、[Model Context Protocol](https://modelcontextprotocol.io/)、pydantic、PyYAML、Typer、zstandard、filelock、[jieba](https://github.com/fxsjy/jieba) 和 sqlite-vec 之上。可选适配器集成了 bm25s、Qdrant、QMD、PageIndex、LangExtract、LightRAG、GraphRAG、Ollama、DeepSeek API 和 Tailscale。评测使用 [LoCoMo](https://github.com/snap-research/locomo)，并只把 [Mem0](https://github.com/mem0ai/mem0) 当作对照基线；memfw 不含 Mem0 的代码。`memfw okf export` 写出 Open Knowledge Format（只用格式，不含 OKF 代码）。

<div align="center">

<img src="docs/assets/banner.svg" alt="memfw banner" width="100%">

# memfw

**给 AI agent 一份放在本机的长期记忆：看得懂、能 diff、信得过。**

**简体中文** · [**English**](README.md)

<a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue?style=flat-square" alt="许可证：Apache-2.0"></a>
<a href="https://www.python.org/"><img src="https://img.shields.io/badge/python-3.11%2B-3776AB?style=flat-square&logo=python&logoColor=white" alt="Python 3.11+"></a>
<a href="https://github.com/LeoLin990405/memfw/releases/tag/v0.8.0"><img src="https://img.shields.io/badge/release-v0.8.0-2563EB?style=flat-square" alt="发布版 v0.8.0"></a>
<a href="#mcp-接口"><img src="https://img.shields.io/badge/MCP-15_tools_(%2B5_opt--in)-8B5CF6?style=flat-square" alt="15 个 MCP 工具，另有 5 个可选"></a>
<a href="#可选适配器"><img src="https://img.shields.io/badge/adapters-12_(off_by_default)-64748B?style=flat-square" alt="12 个适配器，默认关闭"></a>

</div>

## 目录

- [概述](#概述)
- [主要特性](#主要特性)
- [项目状态](#项目状态)
- [安装](#安装)
- [快速上手](#快速上手)
- [核心概念](#核心概念)
- [MCP 接口](#mcp-接口)
- [配置](#配置)
- [架构](#架构)
- [可选适配器](#可选适配器)
- [隐私与安全](#隐私与安全)
- [测试与评测](#测试与评测)
- [版本与路线图](#版本与路线图)
- [文档](#文档)
- [开发](#开发)
- [参与贡献](#参与贡献)
- [致谢](#致谢)
- [许可证](#许可证)

## 概述

memfw 给 AI agent 一份长期记忆，以普通文件的形式放在你自己的机器上。它做三件事：

1. **记忆就是文件。** 每条记忆是 vault 目录里的一个 Markdown 文件。每次改动都追加进一条哈希链事件日志；检索用的索引随时可以删掉重建。
2. **收集 agent 说过的话。** 它读取 16 个 agent CLI 和应用的会话记录，汇进一个本地、脱敏的会话库。共享规则允许的 agent 可以搜索、阅读、接着做另一个 agent 的工作。
3. **谨慎地把这些变成更好的记忆。** 「做梦」（dream）拿记忆和对话记录核对，提出确认、更正、合并、经验和技能草稿。这些都只是候选，进不进 vault 由人决定。

agent 通过本地 MCP 服务（`memfw-mcp`）使用 memfw；人用 `memfw` 命令行。

```
agent CLI / 应用 ──读取器──► 会话库（本地、脱敏）
        │                           │
        │ MCP                       ├─► 会话 worker ─► 摘要、片段
        ▼                           ├─► 交接包（换一个 agent 接着做）
     memfw-mcp ──► Runtime ──► vault ◄─┴─► 做梦（只出候选）
                    │            ├─ memories/*.md          （真相来源）
                    │            ├─ attachments/*.md       （附件记录；原件在 vault 外）
                    │            ├─ events.jsonl           （哈希链审计日志）
                    │            └─ index.sqlite3          （FTS5；可重建）
                    │
                    ├─ 默认检索：在这个索引上做 fts / hybrid / vector
                    └─ 可选的召回内核
                          ├─ 内置来源（FTS、会话库）
                          └─ 适配器，配置后才启用（bm25s、Qdrant、QMD、remote……）
```

## 主要特性

- **Markdown 是权威。** 记忆是能读、能改、能 diff 的文件；SQLite 索引只是派生投影，可以重建。
- **审计链。** 哈希链 JSONL 事件日志记录每一次状态变化，`memfw log verify` 可以证明它完整。
- **先核对再写入。** agent 只提交候选，写入闸门做检查，最后由人应用。模型推断出的内容始终标为推断。
- **所有 agent 共用一个会话库。** 16 个读取器，进出两道脱敏，按应用设置共享规则，也可以退出。
- **交接。** 生成一个交接包，让另一个 agent 接着做。
- **降级看得见。** 检索响应和完整的上下文包都带 `retrieval_health`，结果为空或不完整时会说明原因。
- **上下文包。** `memory_context` 返回一个有 token 预算、按槽位组织、带版本键和溢出 id 的上下文包。
- **目录与准入。** 一个 SQLite 目录、一套准入规则，统一管隐私、租户和生命周期，选择接入的读取路径都共用它。
- **附件作为证据。** PDF、图片、音视频的原件放在 vault 外，vault 只存记录；一张截图最多只算「观察」。
- **分层内核，端口可替换。** 13 个端口契约，配有替换演练；可选适配器通过端口接入，从不直接写 vault。
- **本地优先。** 内核不调用任何模型，也不需要联网；凡是可能连到云服务的功能都默认关闭，必须显式打开。

## 项目状态

| | |
|---|---|
| 最新版本 | **v0.8.0**，2026-12-01（[发布说明](https://github.com/LeoLin990405/memfw/releases/tag/v0.8.0)、[更新日志](CHANGELOG.md#080--2026-12-01)） |
| 同日发布 | v0.6.0（召回内核和适配器）、v0.7.0（目录、准入和写入链路） |
| 分发方式 | 源码和本地构建的 wheel，没有发布到 PyPI |
| 支持的 Python | 3.11 及以上。CI 在 3.11 上跑；测试套件也在 3.14 上跑过 |
| vault 格式 | `vault.yaml` 的 `schema_version: 1`，自 0.2.0 起没有变化。升级说明见 [CHANGELOG](CHANGELOG.md) |
| 下一步 | 0.8.1 开发中，是修复版本，见[版本与路线图](#版本与路线图) |

**v0.8.0 的已知问题**

- **trigram FTS 路径上的中文问句。** 当 SQLite 用 `trigram` 分词器建索引时，`memfw search` 和 MCP 的 `memory_search`（`fts` 模式，以及没有 embedder 的 `hybrid`）不会对中文问句分词，所以中文问题的命中率低于用 jieba 分词的 `memfw index search`。这个问题在 0.8.0 之前就存在，0.8.0 没有改变它，计划在 0.8.1 修复。在那之前，中文内容请用 `memfw index search`。接了 embedder 的 `hybrid` 检索不在发版对比的范围内；遇到嵌入门控、可恢复的错误或没有结果时，它会退回同一条 FTS 路径；嵌入指纹不匹配（`embedder_mismatch`）时检索直接停止，不回退到 FTS。
- **有两个本地包要手动装。** 根包没有把 `memfw-catalog-contract` 和 `memfw-catalog` 声明为依赖。命令行启动时就会导入 `memfw_catalog_contract`，不装的话 `memfw --version` 会报 `ModuleNotFoundError`；目录相关命令运行时才导入 `memfw_catalog`。下面的安装步骤会和 CI 一样把这两个包装上。
- **对时间敏感的测试。** 有少数测试断言耗时上限，在慢或繁忙的机器上可能失败，但不代表代码有缺陷。CI 恰好排除了 10 个这样的测试节点，另外单独跑。
- **评测范围。** 发版门禁不包括对生产记忆服务的在线评测，见[测试与评测](#测试与评测)。

## 安装

**环境要求：** Python 3.11+；推荐使用 [uv](https://docs.astral.sh/uv/)。

```sh
git clone https://github.com/LeoLin990405/memfw.git
cd memfw
git checkout v0.8.0
uv venv .venv && uv sync --frozen --extra dev
uv pip install -e ./packages/memfw-catalog-contract -e ./packages/memfw-catalog
. .venv/bin/activate
memfw --version          # memfw 0.8.0
```

不用 uv：`python -m venv .venv && . .venv/bin/activate && pip install -e '.[dev]' ./packages/memfw-catalog-contract ./packages/memfw-catalog`（和 CI 用的命令相同）。

装好后有两个命令：`memfw`（命令行）和 `memfw-mcp`（stdio MCP 服务）。`memfw --help` 把命令分成日常、审批、运维、导出四组。

可选适配器和独立包是 `packages/` 下单独的 wheel，用 `uv build --wheel --package 包名` 构建。`memfw-adapter-remote` 不是工作区成员，要按路径构建：`uv build --wheel ./packages/adapters/memfw-adapter-remote`。见[可选适配器](#可选适配器)。

## 快速上手

建一个 vault，加一条记忆，然后检索：

```sh
memfw init ./demo-vault
memfw add --root ./demo-vault \
  --id note-1 --title 'Local demo' --body 'The greenhouse sensor reports 18 degrees.'
memfw index rebuild --root ./demo-vault
memfw index search greenhouse --root ./demo-vault
memfw log verify --root ./demo-vault
```

接入 MCP 客户端。用 `--app`（或 `MEMFW_APP`）写明应用名，会话共享规则才能对它生效：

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

Claude Code：`claude mcp add memfw -- memfw-mcp --root /path/to/vault --app claude`。Codex、Cursor、Gemini、Kimi、Grok、OpenCode 等运行同一个服务命令和参数，换成各自的 `--app` 名；各客户端注册服务的方式不同，见 [`docs/conversations-share.md`](docs/conversations-share.md)。

## 核心概念

| 概念 | 一句话说明 | 详见 |
|---|---|---|
| vault | 一个装着 Markdown 记忆、`vault.yaml` 和 `events.jsonl` 的目录 | [使用指南：vault 结构](docs/user-guide.zh-CN.md#️-vault-结构) |
| 事件日志 | 只追加、带哈希链的变更记录 | [使用指南：记忆相关命令](docs/user-guide.zh-CN.md#-记忆相关命令) |
| 索引 | 从 vault 重建的 FTS5（及可选向量）投影 | [`docs/retrieval-architecture.md`](docs/retrieval-architecture.md) |
| 候选 | agent 的写入落在 `_candidates/`，由人应用 | [使用指南：隐私与权限](docs/user-guide.zh-CN.md#-隐私与权限) |
| 会话库 | 16 个 agent 的脱敏对话记录，按规则共享 | [使用指南：会话库](docs/user-guide.zh-CN.md#-会话库所有-agent-汇到一处) |
| 交接 | 让另一个 agent 接着做的交接包 | [`docs/handoff.md`](docs/handoff.md) |
| 做梦 | 离线、先核对的整理，只出提案 | [`docs/dream.md`](docs/dream.md) |
| 召回内核 | 在内置来源和已配置的适配器之间做有界召回 | [`docs/ports-and-recall.md`](docs/ports-and-recall.md) |
| 上下文包 | 给 agent 的有预算、带版本、按槽位组织的上下文 | [`docs/ports-and-recall.md`](docs/ports-and-recall.md) §4 |
| 目录 | 覆盖记忆和笔记的一个 SQLite 目录和一套准入规则 | [`contracts/`](contracts) |
| 附件 | vault 里只存记录，原件和文本代理在 vault 外 | [`docs/attachments.md`](docs/attachments.md) |

完整的命令和选项说明见[使用指南](docs/user-guide.zh-CN.md)。

## MCP 接口

`memfw-mcp --root VAULT --app NAME` 通过 stdio 提供一个 vault。agent 不能新增或修改记忆内容：`memory_remember` 只把候选暂存到 `_candidates/remember/`，由人来应用。检索默认有机械性的副作用：`memory_search`（`hybrid`、`vector`、`two_stage` 模式）命中冷记忆或占位记忆时会把它预热（重写这条记忆文件里的 tier，并追加一条 tier 事件），还会记录访问事件。`MEMFW_RECORD_ACCESS=0` 会把这两样都关掉。

**默认工具（15 个）**

| 分组 | 工具 |
|---|---|
| 记忆 | `memory_search`、`memory_get`、`memory_remember`、`memory_related`、`memory_context`、`memory_status` |
| 会话记录索引 | `history_list`、`history_search`、`history_read` |
| 会话库 | `conversations_search`、`conversations_list`、`conversations_get`、`conversations_handoff` |
| 做梦 | `dream_run`、`dream_list` |

**可选工具（5 个）**，打开对应开关才会列出：

| 工具 | 开关 |
|---|---|
| `memory_used` | `vault.yaml` 里 `runtime.usage.enabled: true`，或 `MEMFW_USAGE_SIGNAL=1` |
| `attachment_search`、`attachment_get` | `mcp.attachments: true` |
| `memory_cited_by` | `MEMFW_KNOWLEDGE_LINKS=1` |
| `card_read` | `MEMFW_KNOWLEDGE_CARDS=1` |

**资源：** `memfw://context/core`、`memfw://context/handoff`、`memfw://context/topics`；打开 `runtime.context.current: true` 后另有 `memfw://context/current`。

每个 `memory_search` 响应、每个完整的 `memory_context` v=2 上下文包和每个 `conversations_search` 响应都带 `retrieval_health`；`v=1` 响应和 v=2 的 `unchanged: true` 简短响应不带。原因码见 [`docs/retrieval-health.zh-CN.md`](docs/retrieval-health.zh-CN.md)。工具参数见[使用指南](docs/user-guide.zh-CN.md#-mcp-工具)。

## 配置

memfw 读取 vault 根目录下的 `vault.yaml`，以及少量环境变量。所有可选功能默认关闭。

| 设置 | 作用 |
|---|---|
| `runtime.recall.adapters` | 为 `two_stage` 召回启用适配器 |
| `runtime.context.current` | 增加 `current` 上下文槽位和资源 |
| `runtime.usage.enabled` | 列出 `memory_used`，在 vault 之外记录使用情况 |
| `runtime.embedding.allow_remote` | 允许使用非回环地址的嵌入服务 |
| `mcp.attachments` | 列出附件工具 |
| `conversation_share`、`conversation_optout` | 哪些应用可以读哪些对话 |
| `conversations.cloud` | 允许使用 `vault.yaml` 里指定的非本地会话后端；在命令行用 `--backend` 指定非本地后端时，还需要 `--allow-cloud` |
| `MEMFW_APP` | 调用方的应用名（等同于 `--app`） |
| `MEMFW_MCP_CLEARANCE` | 把 MCP 读取限制在指定隐私级别，例如 `public,shared` |
| `MEMFW_EMBEDDING_URL` | `hybrid` 和 `vector` 检索用的嵌入服务地址 |
| `MEMFW_RECORD_ACCESS=0` | 关掉检索的副作用（访问事件和命中预热）；`memory_remember` 等工具仍会暂存候选 |

其余设置见[使用指南](docs/user-guide.zh-CN.md)和 [`docs/ports-and-recall.md`](docs/ports-and-recall.md)。

## 架构

memfw 按层划分，只允许向下依赖，由 CI 强制检查。

| 层 | 内容 |
|---|---|
| `L0-ports` | `memfw.ports`：端口协议、值类型和契约测试工具（只用标准库） |
| `L2` 内核 | 模型、存储、事件日志、策略、本体，以及 `Repository` 门面 |
| `L1` 投影 | `index`、`notes`、`history`、`related`、`retrieval` 等（从 vault 重建） |
| `L3` 能力 | `recall`、`context`、`capture`、`conversations`、`dream`、`handoff`、`okf` 等 |
| `L4-runtime` | `memfw.runtime`，组装根 |
| `L5-interface` | 命令行和 MCP 服务 |

- `tests/test_architecture_layers.py` 发现向上依赖、循环依赖或未归类的模块时，构建直接失败。
- `memfw.ports.PORT_VERSIONS` 列出 13 个端口。多数端口有两个以上的实现，并且都通过同一套契约检查（`tests/test_swap_drills.py`）。
- `packages/` 下的包（`memfw-ports`、`memfw-recall`、`memfw-catalog`、`memfw-catalog-contract`、`memfw-pipeline`、`memfw-wiki-gate` 和各个适配器）都能单独构建成 wheel。CI 在源码树之外构建并安装其中 17 个（上面 6 个，加上 12 个适配器中的 11 个），对其中 15 个跑冒烟测试；`memfw-catalog` 和 `memfw-catalog-contract` 只安装、没有冒烟入口。`memfw-adapter-remote` 不在这个任务里。

更多内容见 [`docs/architecture.md`](docs/architecture.md) 和[使用指南](docs/user-guide.zh-CN.md#-架构分层与端口)。

## 可选适配器

适配器是 `packages/adapters/` 下的独立包。memfw 对它们没有硬依赖：只有配置了某个适配器才会导入它，配置之前都不启用。召回适配器宕机或变慢时会标为降级，FTS 照常返回结果。派生类适配器的产出只能以候选的形式、经过审核后进入 vault。

| 适配器 | 端口 | 用途 |
|---|---|---|
| `memfw-adapter-bm25s` | `RecallProvider` | 进程内 BM25 排序，用 jieba 分词 |
| `memfw-adapter-qdrant` | `RecallProvider` | 基于 Qdrant 服务的语义召回 |
| `memfw-adapter-qmd` | `RecallProvider` | 基于 QMD 记忆投影和笔记的召回 |
| `memfw-adapter-pageindex` | `RecallProvider` | 长文档的树状检索 |
| `memfw-adapter-remote` | `RecallProvider` | 从配置的远端返回引用 |
| `memfw-adapter-deepseek` | `ModelBackend` | 会话摘要和标签（云端；需显式开启） |
| `memfw-adapter-ocr` | 代理生成器 | 用本地引擎为 PDF 和图片附件生成文本代理 |
| `memfw-adapter-langextract` | `Deriver` | 有原文依据的实体和关系 |
| `memfw-adapter-lightrag` | `Deriver` | 通过运维方自建的 LightRAG 服务派生图 |
| `memfw-adapter-graphrag` | `Deriver` | 离线批量跑 GraphRAG 图和报告 |
| `memfw-adapter-wikigen` | `Deriver` | 通过本地模型生成带引用的 wiki 页面候选 |
| `memfw-adapter-tailnet` | `Ingestor` | 从 `tailscale status --json` 生成主机清单候选 |

版本、隐私规则和配置方法见[使用指南](docs/user-guide.zh-CN.md#-可选适配器)、[`docs/COMPONENTS.zh-CN.md`](docs/COMPONENTS.zh-CN.md) 和各包的 `README.md`。

## 隐私与安全

- **默认只在本机。** vault、索引和会话库都在你自己的机器上；模型和云端相关的钩子不显式打开就不启用。
- **隐私级别。** 每条记忆可以是 `public`、`shared` 或 `local-private`。读取时取字段、隐私标签和 `sensitivity` 里最严格的一个；无法识别的值一律不放行。每个出口（MCP、HTTP、OKF 导出、笔记）都可以选择设置 clearance。
- **脱敏。** 对话记录进库时脱敏一次，每次读取、交接、生成候选时再脱敏一次。看起来含有秘密的整轮对话直接不存正文。
- **模型端点。** 不是 loopback 地址的嵌入服务只会收到 `public` / `shared` 的记忆和笔记，收不到任何查询文本，所以 `hybrid` / `vector` 检索改由 FTS 回答（`semantic_query_withheld`）；不是 loopback 的笔记重排服务或查询改写器会被跳过。用 `MEMFW_EMBEDDING_ALLOW_REMOTE=1`、`runtime.embedding.allow_remote: true` 或 `--allow-remote` 明确放开。**例外：** `code index` / `code search --embedding-url` 会把源代码和查询按原样发过去，只把它指向 loopback 服务。
- **私有存储。** 会话库、worker 状态和交接存储默认放在 `~/.local/share/memfw/`，目录权限 `0700`、文件权限 `0600`。这几类存储的位置如果在 git 工作树、vault 或同步文件夹里，会被拒绝。
- **人工把关。** 默认 `permissions: propose_then_confirm`：agent 提议，人来应用。
- **出错即拒绝。** 在 `strict` 策略下，未知或互相冲突的隐私标签不会放宽访问。

完整规则见[使用指南](docs/user-guide.zh-CN.md#-隐私与权限)。如需报告安全问题，请开一个不含利用细节的 GitHub issue，并请求私下联系方式。

## 测试与评测

### v0.8.0 的发版门禁

| 门禁 | 结果 |
|---|---|
| GitHub Actions `checks`，在 `f6d5a6a5` 上的 PR 运行（Ubuntu，CPython 3.11.18） | 17,009 通过、73 跳过、28 xfail、15 xpass、0 失败。CI 排除了 10 个对时间敏感的测试节点，单独运行 |
| 同一次运行里的静态检查 | `ruff` 全部通过；`mypy` 在 `src`（304 个文件）、`memfw-pipeline`（10 个）、`memfw-wiki-gate`（7 个）上都没有问题 |
| GitHub Actions `standalone-wheels` | 通过：17 个包（6 个核心包和 11 个适配器）各自构建成 wheel 并在源码树之外安装，其中 15 个跑了冒烟测试（两个 catalog 包只安装）；`memfw-adapter-remote` 不在这个任务里 |
| 同一提交上的 push 工作流 | 只重跑失败的任务后通过。第一次运行撞上一个耗时阈值（1.034 秒，上限 1.0 秒），阈值没有修改 |
| 自托管 Gitea 预检，run ID 316（三个 Linux 分片、quality、standalone、macOS） | 最后一次运行六个任务全部通过。第一次 macOS 运行报告的 FTS 和耗时不一致，在不改动的情况下重跑通过。没有跑 Windows 任务 |
| 验收测试 | [`tests/acceptance/`](tests/acceptance) 下 14 个套件，每个都有文件清单。作者独立性按 change 逐个审计；0.8.0 的评测工具套件（`eval_tool_080`）没有通过独立性审计，记为缺口 |

### 评测

- **私有题库配对对比**（发版后补跑，只公开汇总数字，不公开题目和逐题结果）。在 36 道私有题上，v0.8.0 的 `memfw index search` 与 v0.5.0 每道题的倒数排名都相同（hit@10 34/36，MRR@10 0.795）。`memfw search` 的 `fts` 模式是 28/36，原因就是[已知问题](#项目状态)里的中文问句问题。没有对生产记忆服务做在线评测。
- **公开题库。** `eval/banks/public-v1`（105 道开发集题）是开发期间使用的公开基准。早期的测量结果和局限见 [`docs/testing/`](docs/testing) 和 [`docs/evaluation.md`](docs/evaluation.md)。
- **有界的研究结论。** 在 LoCoMo 上做的保留和整理策略研究，各策略之间总体上没有显著差异（另有一个探索性的分类别结果单独报告）。这些结果按「有界的负结果」报告，不作为质量结论，见 [`docs/evaluation.md`](docs/evaluation.md)。

自己运行测试套件的方法见[开发](#开发)。

## 版本与路线图

| 版本 | 日期 | 主要内容 |
|---|---|---|
| **0.8.0** | 2026-12-01 | 可选的全词 FTS 回退、llama.cpp 和 TEI 重排后端（默认关闭）、嵌入指纹检查、评测工具 |
| 0.7.0 | 2026-12-01 | 目录契约和目录包、统一准入、记忆与知识的关联、写入闸门接线、听写历史导入 |
| 0.6.0 | 2026-12-01 | 有界召回内核、统一召回适配器、笔记分块、会话 v3、做梦 v0、可检索记忆、Qdrant 和远程召回 |
| 0.5.1 | 2026-11-22 | 会话卡片、交接续接键、`conversations get --around`（未打 tag） |
| 0.5.0 | 2026-11-20 | Stage 流水线、LLM Wiki 契约、检索和上下文响应带 `retrieval_health` |
| 0.4.0 | 2026-11-18 | 附件、类型化边图、`memfw-http/3`、第一批适配器 |
| 0.3.0 | 2026-11-17 | 带端口的分层内核、上下文包 v2、隐私级别 |
| 0.2.0 | 2026-11-15 | 笔记、会话记录索引、会话库、交接、做梦、OKF 导出 |
| 0.1.0 | 2026-11-04 | 第一个独立内核 |

每个版本的内容和升级说明见 [`CHANGELOG.md`](CHANGELOG.md)，各版本的测试记录在 [`docs/testing/`](docs/testing)。

**路线图**

- **0.8.1**（开发中）是修复版本：把笔记网关接进 MCP 服务，修复 trigram 路径上的中文问句分词，并解决整合 0.8.0 时发现的问题。
- **0.8.x 之后**项目进入维护和打磨阶段：稳定性、实测效果、文档和架构决策记录。新能力以可选适配器的形式，通过现有端口接入。

## 文档

| 文档 | 内容 |
|---|---|
| [`docs/user-guide.zh-CN.md`](docs/user-guide.zh-CN.md)（[English](docs/user-guide.md)） | 命令、会话库、交接、做梦、MCP 工具、隐私、升级、联邦、适配器 |
| [`docs/architecture.md`](docs/architecture.md) | 包的分层、导入守卫、组装根 |
| [`docs/ports-and-recall.md`](docs/ports-and-recall.md) | 端口契约、召回协调器、上下文包、怎么写一个适配器 |
| [`docs/retrieval-architecture.md`](docs/retrieval-architecture.md)、[`docs/retrieval-health.zh-CN.md`](docs/retrieval-health.zh-CN.md) | 检索设计和 `retrieval_health` 原因码 |
| [`docs/conversations-share.md`](docs/conversations-share.md)、[`docs/history.md`](docs/history.md)、[`docs/handoff.md`](docs/handoff.md) | 会话库、会话记录索引、交接 |
| [`docs/dream.md`](docs/dream.md)、[`docs/epistemic-and-experience.md`](docs/epistemic-and-experience.md) | 整理、认知类型和写入闸门 |
| [`docs/attachments.md`](docs/attachments.md)、[`docs/attachment-proxies.md`](docs/attachment-proxies.md) | 附件和文本代理 |
| [`docs/COMPONENTS.zh-CN.md`](docs/COMPONENTS.zh-CN.md) 和 `docs/adapter-*.md` | 组件和适配器 |
| [`docs/evaluation.md`](docs/evaluation.md)、[`docs/testing/`](docs/testing) | 评测证据和测试记录 |
| [`contracts/`](contracts) | 带版本的行为契约 |
| [`CHANGELOG.md`](CHANGELOG.md) | 版本历史和升级说明 |

## 开发

```sh
uv sync --frozen --extra dev
uv pip install -e ./packages/memfw-catalog-contract -e ./packages/memfw-catalog
.venv/bin/python -m pytest -q
.venv/bin/python -m ruff check src/memfw tests
.venv/bin/python -m mypy src
```

- 测试套件请**串行**运行。`pytest-xdist` 会让对时间敏感的测试误报失败。
- 运行前清掉代理变量（`HTTP_PROXY`、`HTTPS_PROXY`），有些测试会启动回环服务。
- 测试只用编造的数据。仓库里没有真实的对话记录、记忆或个人数据。
- 设置 `MEMFW_STANDALONE_WHEELS=1` 会额外构建、安装并冒烟测试独立 wheel（需要 `uv`）。

源码目录结构见[使用指南](docs/user-guide.zh-CN.md#-架构分层与端口)。

## 参与贡献

欢迎提 issue 和 pull request。提 PR 之前：

1. 运行 `pytest -q`、`ruff check src/memfw tests` 和 `mypy src`；
2. 不要包含个人数据、凭证、私人笔记、真实对话记录或真实记忆；
3. 评测结论要有边界，并附上支撑它的报告或产物链接。

所有 CI 检查都通过后，PR 才会合并。

## 致谢

memfw 构建在 [SQLite FTS5](https://www.sqlite.org/fts5.html)、[Model Context Protocol](https://modelcontextprotocol.io/)、[pydantic](https://github.com/pydantic/pydantic)、[PyYAML](https://github.com/yaml/pyyaml)、[Typer](https://github.com/fastapi/typer)、[zstandard](https://github.com/indygreg/python-zstandard)、[filelock](https://github.com/tox-dev/filelock)、[jieba](https://github.com/fxsjy/jieba) 和 [sqlite-vec](https://github.com/asg017/sqlite-vec) 之上。适配器集成了 [bm25s](https://github.com/xhluca/bm25s)、[Qdrant](https://github.com/qdrant/qdrant)、[QMD](https://github.com/tobi/qmd)、[PageIndex](https://github.com/VectifyAI/PageIndex)、[LangExtract](https://github.com/google/langextract)、[LightRAG](https://github.com/HKUDS/LightRAG)、[GraphRAG](https://github.com/microsoft/graphrag)、[Ollama](https://github.com/ollama/ollama)、[DeepSeek API](https://api-docs.deepseek.com/) 和 [Tailscale](https://tailscale.com/)。评测使用了 [LoCoMo](https://github.com/snap-research/locomo)，并且只把 [Mem0](https://github.com/mem0ai/mem0) 作为对比基线，memfw 不含任何 Mem0 代码。`memfw okf export` 输出 [Open Knowledge Format](https://github.com/GoogleCloudPlatform/open-knowledge-format)（只用格式，不含 OKF 代码）。

## 许可证

本项目采用 [Apache License 2.0](LICENSE)。`src/memfw/ontology/t2s.py` 中的繁简转换表来自 [OpenCC](https://github.com/BYVoid/OpenCC)（Apache-2.0），见 [`NOTICE`](NOTICE)。第三方许可证文本在 [`licenses/`](licenses)。

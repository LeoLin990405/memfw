# memfw 路线图

> 本文统一跟踪 [CHANGELOG](../CHANGELOG.md) 之后的工作。基线为 `main` @ `5eeb0d6b`（v0.8.7）。下列版本、命令和验收条件均为计划。合并后再更新状态，发布以标签为准。

## 0. 怎么读

- 每个阶段有目标、任务表和验收。任务是摘要。做之前先写该任务的 OpenSpec change（`openspec/changes/<change-id>/design.md`，回答五个问题），以那份为准。
- 每个阶段过完门禁才开下一阶段。门禁：规格与验收套件固定、静态检查、全量测试、关闭态逐字节不变与分层、评审记录、文档与行为同一个 pull request、tag 只打在 `main` 运行成功的提交上。
- 失败处理：任一门禁失败就开修复轮，最多三轮。第三轮仍失败，停下交维护者裁决，不带病进入下一阶段。
- 「依赖」一列写的是必须先完成的任务。没有依赖的任务可以并行。
- 每个新开关默认关。关闭态的回复逐字节不变。每个开关登记「何时改默认」的评测条件。

## 1. 不变的原则

- Markdown 是唯一真相，索引和投影都可重建。
- 模型只出候选，人批准后才入库。
- 内核不联网、不调模型。联网和模型只存在于默认关闭的适配器包里。
- 不新建平行系统：「工厂」是把已建好但没接线的模块串起来，再加统一的阶段记录、候选账本和评测门。

## 2. 阶段总览

| 阶段 | 版本 | 主题 | 状态 |
|---|---|---|---|
| P0 | 0.8.8 | 止血与基线：判定红灯、补发布纪律、修文档、核实疑似缺陷 | 进行中 |
| P1 | 0.9.0 | 度量、契约与可见：档位暴露、题库 v2、评测门、工厂契约、工厂状态页 | 未开始 |
| P2 | 0.9.x | 共享底座：溯源、生命周期、去重、强度、按调用方 clearance、候选账本 | 未开始 |
| P3 | 0.10.0 | 知识工厂（K 线：外部来源 → 知识资产） | 未开始 |
| P4 | 0.10.x | 记忆工厂（M 线：本机会话 → 记忆与技能），与 P3 并行 | 未开始 |
| P5 | 1.0 | 检索规模、默认安全、拆大文件、契约冻结 | 未开始 |

## 3. P0 止血与基线（0.8.8）

目标：能说清 v0.8.7 是否可发布。恢复 0.8.3 的发布纪律。文档不再给出错误契约。疑似缺陷有红绿测试定论。不加任何功能。

| 编号 | 任务 | 产出 |
|---|---|---|
| P0-1 | 延迟门禁判定：在 `5eeb0d6b` 与 `2daf910b` 上各测 10 次，手动触发 3 次 `main` 的 CI。处理 `tests/test_fleet_memory_busy_isolation.py` | `reports/latency-gate-0.8.7.md` |
| P0-2 | 发布卫生：`CHANGELOG.md` 加 `Unreleased`，写明 0.8.4 和 0.8.5 随 0.8.6 发出，更正 0.6.0 和 0.7.0 的标题，新增发版流程 | `docs/RELEASING.md` |
| P0-3a | 文档漂移（契约类）：`recall-kernel.md`、`RELEASE-READINESS.md`、`adapter-wikigen.md`、`adapter-bm25s.md`、`retrieval-architecture.md`、`cli-mcp-parity.md` | 文档与代码一致 |
| P0-3b | 文档漂移（叙述类）：两份 README 的迭代表与 reader 表、`attachments.md`、`history.md`、`large_files_plan.md`、`docs/testing/`、残留 TODO。把不经模型的 wiki 改称抽取式 wiki | 同上 |
| P0-3c | 漂移守卫：文档里的档位名等于代码的 `TIERS`。文档提到的 `memfw wiki` 子命令在 CLI 里存在 | `tests/test_docs_contract_drift.py` |
| P0-4 | 覆盖率基线：`pytest-cov` 进 dev extra，夜间运行只记录不拦截，给出三个大模块的分模块数字 | `reports/coverage-baseline-0.8.7.md` |
| P0-5 | 疑似缺陷红绿核实：(a) bm25s 的 wiki 准入不校验 `source_hash`。(b) delta 与基座分数混排的名次倒置率。(c) 0.7.0 的 F1–F3 隐私 HOLD 是否仍成立。(d) `WikiStore.put` 无 fsync、无锁。(e) #138 终审 P2 条目的去向 | 每项「已修并有回归测试」或「证伪并写明证据」 |
| P0-6 | 流程恢复：pull request 模板。为 0.8.5、0.8.6、0.8.7 补回溯 OpenSpec。审计冻结验收套件的改动 | `.github/PULL_REQUEST_TEMPLATE.md`、`reports/frozen-suite-audit-0.8.4-0.8.5.md` |
| P0-7 | 唯一路线图（本文） | `docs/ROADMAP.md` |

验收时核对两版延迟数据、CI 结果、文档与契约检查、疑似缺陷的回归或证伪证据。仅修订文档不能判定 v0.8.7 可发布。

## 4. P1 度量、契约与可见（0.9.0）

目标：agent 能发起分档查询。评测能按档出数并在 CI 拦回退。两条工厂线的契约定稿。一条命令看到两条线每个环节的存量和积压。

| 编号 | 任务 | 依赖 |
|---|---|---|
| P1-1 | MCP 暴露 `tier`：`memory_search` 与 Fleet `recall` 的 schema 加枚举（默认 `fast`），透传到 `Runtime.search(tier=)`。在 `tests/test_mcp_split.py` 登记预期变更 | P0 |
| P1-2 | 题库 v2：无共同词改写、CJK 短查询、已被取代的旧事实、需经 wiki 或卡片一跳的证据，另加跨租户与私密探针。每类 160 题 | P0 |
| P1-3 | 评测门：`eval/gate.py` 与 CI 的 `eval-gate` job。硬门：各档各出口 `forbidden_in_topk_rate` 与 `other_tenant_in_topk_rate` 等于 0。`c5_bench` 不低于提交的基线。p95 不超过 4.0 秒 | P1-1、P1-2 |
| P1-4 | 隐私可见：状态页加原因码 `clearance_unset`。`memfw privacy audit` 报告 `operator` 全读与只读服务租户未绑定 | P0 |
| P1-5 | 工厂契约：`StageRecord`、`ProvenanceRecord`、生命周期词表、候选信封（`src/memfw/ports/factory.py`）。`provenance_sync` 的纯函数下沉为 `src/memfw/ports/provenance.py` | P0-6 |
| P1-6 | 工厂状态页（只读）：`memfw factory status [--json]`，K 线与 M 线各环节的存量、积压与最老年龄 | P1-5 |
| P1-7 | 召回契约 v2：重写 `docs/recall-kernel.md`（三档、SAG、各档 `FilterPolicy` 语义、rerank 允许挂在哪）。一并裁定「`balanced` 收到显式重源不置 `partial`」这条例外和 `RecallBoundary.tier` 必填对旧调用方的影响 | P0-3a |
| P1-8 | 推迟小修 A 组，各带红绿测试：`fix-cli-error-width-non-tty`。`fix-pageindex-read-path-chmod`。Fleet 遇非文本 `type` / `trust` 整次失败。tombstone sidecar 被换成 FIFO。`wire-request-snapshot-new-paths`。`delete --dry-run` 的 traceback | P0-7 |

验收：`tests/test_mcp_split.py`、`tests/test_recall_sag_tiers.py`、评测门通过、`memfw factory status --json` 可读、`tests/test_architecture_layers.py` 通过。另加一条人工验收：真实 MCP 会话里 `memory_search(tier="balanced")` 返回带 `scope` 的结果，`tier="fast"` 的回复与基线逐字节一致。

回滚：`tier` 不传即旧行为。`eval-gate` 可先设为非必需检查再移除。`factory status` 只读，删命令即可。

## 5. P2 共享底座（0.9.x）

目标：两条线共用的五件事各有一份实现，全部默认关，每项附 v2 题库对比报告。

| 编号 | 任务 | 依赖 |
|---|---|---|
| P2-1 | 溯源接进 wiki 读路径：`servable_source` 在哈希不符时对账。引文仍逐字存在则继续提供并标 `needs_recheck`，引文被改则在宽限期内带 `stale` 提供，过期下线。隐私判定不放宽。手工改 Markdown 没有事件时按现状下线。bm25s `extras.py` 同步同一判定。依 P0-5(a) 结果核对来源哈希和权限变化 | P1-5、P0-5 |
| P2-2 | 生命周期词表一致性：记忆、wiki、知识卡、候选的状态映射到统一常量，加一致性测试。不迁移存量 | P1-5 |
| P2-3 | 去重接入：`dedup_lsh_candidates` 放在 `_merge_candidates` 之前，替代每组 500 条的两两上限 | 决定 D5 |
| P2-4 | 使用信号进强度：从 `memory_used` 的投影算 `strengths`，传给 `BudgetAwareTierPolicy.plan`。不改 frontmatter | P1-3 |
| P2-5 | SAG 读时序边：`structure_edges` 优先读 `SqliteProjectionStore`，带 `as_of` 过滤，校验不过就回退扫描。取样排序后截取 | P1-3 |
| P2-6 | 按调用方 clearance：`resolve_caller_scope` 读 `vault.yaml` 的 `mcp.callers.<app>.clearance`。已有 vault 行为不变 | P1-4 |
| P2-7 | 统一候选账本：扩展 `candidates list`，覆盖 `_candidates/` 下全部种类与 wiki 的 staged，带线别、生产者、年龄 | P1-5 |
| P2-8 | 拆分前的特征测试：给 `fleet_compat.py` 按工具组补字节对比金样，覆盖率只升不降 | P0-4 |

验收：`tests/test_llm_wiki.py`、`tests/test_provenance_zero_gap_sync.py`、独立测试者写的黑盒套件 `tests/acceptance/factory_base`、`python -m eval.dreams`、评测门、`memfw candidates list --json`。黑盒套件必须覆盖四个场景：源文档只改格式后召回不中断。源内容被改后条目在宽限期内带 `stale`、到期消失。两个 app 配不同 clearance 时结果集不同且互不暴露对方不可见条目是否存在。已有 vault 不加配置时回复逐字节不变。

回滚：每项一个开关，关掉即旧路径。`WikiEntry` 的新字段旧读者会忽略。

## 6. P3 知识工厂（0.10.0）

目标：`memfw factory run knowledge` 把一个外部来源从采集一路走到「等人审的 wiki 候选」，批准后可召回、可导出，源变动后能保鲜或下线。

| 编号 | 任务 | 依赖 |
|---|---|---|
| P3-0 | 找回或重写 `decouple-kb-from-core` 的 P0 规格，范围由维护者确认（决定 D3。现状见第 10 节） | P0-7 |
| P3-1 | 采集阶段（`runtime/factory_knowledge.py`）：经 `ports/registry.py` 找到已装的 Ingestor，统一走 `stage_candidates`，按内容哈希幂等 | P2 |
| P3-2 | 抽取阶段：从已放行视图生成 `memfw-wiki-job/1`，按概念聚合多源。现有 `wiki/job_builder.py` 保留为抽取式后端 | P2-2 |
| P3-3 | 生成与闸门接线：运行时按入口点可选加载 `memfw_adapter_wikigen` 与 `memfw_wiki_gate.check_page`，没装则记 `not_configured`。worker 侧与 intake 侧各过一次闸门 | P3-2、P2-1 |
| P3-4 | 人审界面：`memfw wiki review`（按节接受或丢弃）与 `memfw wiki apply`。不自动批准 | P3-3 |
| P3-5 | wiki 检索规模：派生索引新鲜时只读使用，取代全量扫描与 2000 条上限。打分从词集合交集换成 FTS5 | P0-5 |
| P3-6 | 资产出口：OKF 导出覆盖多源页面。补 `--clearance public --include-wiki` 回归测试。知识卡与 wiki 句子按 `memory-knowledge-links-v1` 互链 | P3-3 |
| P3-7 | 定时运行与 Pipeline P1b 收尾：K 线阶段可由 `memfw-pipeline` 调起。健康检查迁到 runner 的状态路径，保留一个版本的兼容写入（决定 D7）。文档写明单写入主机 | P3-1 |
| P3-8 | 附件代理余项：记录里的 `pages` / `width` / `height` / `duration`、标记 `reviewed`、`attach_missing` 事件 | 无 |
| P3-9 | K 线评测：评测门加 K 臂（引用有效率 100%、保鲜正确率、「需经 wiki 一跳」类 recall@10）。一万条 wiki 的 p95 基准 | P3-3、P3-5 |

验收：`memfw factory run knowledge --source <fixture> --dry-run --json`。黑盒套件 `tests/acceptance/knowledge_factory`。`memfw okf export <dir> --clearance public --include-wiki`。含 K 臂的评测门。黑盒套件必须证明五件事：全流程不写 `memories/`。没装 wikigen 时命令成功并报 `not_configured`。闸门拒绝的句子进不了人审队列。未批准的页面不可召回。`local-private` 来源的内容不出现在任何远端出口。

回滚：wikigen 与 wiki-gate 是可选包，卸载或关开关即回到抽取式。多源页面是新文件前缀，旧读者不识别就不提供。

## 7. P4 记忆工厂（0.10.x，与 P3 并行）

目标：`memfw factory run memory` 把会话从索引一路走到候选。人审吞吐提上去。经验点和技能有合规的落地出口。

| 编号 | 任务 | 依赖 |
|---|---|---|
| P4-1 | M 线编排（`runtime/factory_memory.py`）：依次调转录索引、`conversations worker`、`dream run`、`dream skills`。复用各自的锁与幂等键。产物只进 `_candidates/` | P2 |
| P4-2 | `dispatch_line` 链接：会话库与 history 索引提供 `links`，让重试与 fan-out 合并在真实运行中生效。含存储迁移（带反向步骤） | P4-1 |
| P4-3 | 审核吞吐：批量审核按影子判定一致性加候选年龄排序。影子模型仍不做决定 | P2-7 |
| P4-4 | 经验点落地：按 `add-experience-store` 的 r12 设计重写规格（r11 审计未过）。加人工晋升命令。之上再做 `add-skill-projection` | P0-7、P2-7 |
| P4-5 | 技能导出：`memfw dream skills export --to DIR`，由人执行。拒绝写入 agent 技能目录的保护不动 | 无 |
| P4-6 | iteration C 与审核边界：开放问题进 context pack。佐证晋升只出报告、不改类型。不做 `memfw dream apply`（决定 D4） | P1-3 |
| P4-7 | 注入回声检测：检索与 `memory_context` 记录 session，识别「agent 复述刚注入的记忆」。新增记录要过隐私评审 | P2-6 |
| P4-8 | 推迟项 B 组：`add-conversation-search-index` rev8、`add-conversation-sort-key-and-bigram-index`、`add-activity-feed` phase A、`wire-candidates-invocation-clock`（可选） | P0-7 |
| P4-9 | 元认知规则：agent 的工作规则作为已审核记忆下发。本阶段只出规格加最小原型 | P4-4 |
| P4-10 | M 线评测：`eval/dreams` 指标不低于基线。千条规模下 dream 用时。候选年龄中位数（先记一个月基线） | P4-1 |

验收：`memfw factory run memory --dry-run --json`。黑盒套件 `tests/acceptance/memory_factory`。`memfw candidates list --line memory --json`。`memfw dream skills export --to <dir>`。黑盒套件必须证明四件事：重复运行不产生新候选。被中断后能续跑。全流程不写权威 Markdown。技能导出拒绝写入已知 agent 技能目录。

回滚：编排是包装层，删命令不影响各子命令。P4-2 的迁移要带反向步骤并在副本上先演练。

## 8. P5 检索规模、默认安全与 1.0 收口

目标：索引不再随 vault 规模线性退化。新 vault 默认安全。巨型文件拆开。端口与 MCP 契约冻结。

| 编号 | 任务 | 依赖 |
|---|---|---|
| P5-1 | rerank 接 `accurate` 档：协议下沉到 `src/memfw/ports/rerank.py`。`tiered_search` 末尾调用，时间不够记 `skipped/deadline`。核对 `expand_query` 与 `next_source` 的经验参数，未接入时在 P1-7 写明限制 | P1-7、P1-3 |
| P5-2 | FTS 增量：`runtime/index.py` 按文件差集更新，保留全量重建兜底，缩短持锁时间 | P2-8 |
| P5-3 | 优化 bm25s 变更检测与缓存开销。保留文件指纹兜底，用全量重建核对排序。 | P0-5 |
| P5-4 | CJK 收尾：`fix-cjk-scoring-followups`。一万节门禁。解析缓存 | P0-1 |
| P5-5 | 新 vault 默认 strict：`memfw init` 写 `security.profile: strict`。远端出口默认 `REMOTE_CLEARANCE`。只读服务在 strict 下必须绑定租户。旧 vault 只警告 | P2-6 |
| P5-6 | 拆大文件：`fleet_compat.py`、`cli.py`、`runtime.py` 按工具组或命令组拆，一个模块一个 pull request，用 P2-8 的金样做字节对比 | P2-8 |
| P5-7 | 推迟项 C 组：`fix-fleet-recall-concurrency`（D3/D4）、`fix-recall-access-readonly`、`fix-related-semantic-rebuild`、`add-risk-matrix-runtime-arm`。M16 降级告警的占位测试转实测 | P0-7 |
| P5-8 | MCP 增补（各自单独做 schema 审查）：`factory_status`、concepts list / show | P3、P4 |
| P5-9 | 1.0 冻结：端口版本、`tools/list` 快照、重写 `docs/RELEASE-READINESS.md`。清理到期开关 | 以上全部 |

验收：评测门。`tests/acceptance/fix-cjk-short-term-scoring`。`python -m eval.risk_matrix`。新建 vault 的 `vault.yaml` 含 `profile: strict`。

- 改默认的条件：v2 题库上相对 `fast` 的 recall@10 增益有统计显著性，才允许讨论把 `balanced`、rerank 或 bm25s 设为默认。
- strict 的判据：新建 vault 不做配置时，非本机出口拿不到 `local-private` 与 `unknown` 记忆。

回滚：P5-2 与 P5-3 各留一个强制全量重建的开关。P5-5 只对新 vault 生效。P5-6 是纯机械移动，可逐个 pull request revert。

## 9. 1.0 之后

- CLI 上的 hybrid / vector / multihop 与 context 命令，以及 CLI `dream list`（决定 D9）：先定「操作者算哪个 app」。
- 可编辑的 Obsidian 视图（每次编辑仍记成事件并经过审核）。
- 更多导入来源（例如听写工具的自定义词表）。
- rev37 更换 embedder：需要两次单独批准（建候选库、看完评测后切配置），批准前只保留运行手册。
- 检索架构的 Stage C / D / E（本地语言模型、训练与蒸馏、影子评测与分代切换）：需要单独批准。

## 10. 0.8.3 推迟项的去向

0.8.3 列出 12 个推迟项，另列经验库、技能投影和知识库解耦。下表标明可恢复的材料。只有派单卡的项目需重写规格，草稿需在实施前核对。查找原稿时，在 Conductor 的 `openspec-draft/changes/<change-id>/` 下按表中名称定位。草稿未随本版本发布。

| change | 范围 | 设计材料 | 落点 |
|---|---|---|---|
| `fix-pageindex-read-path-chmod` | PageIndex 的读路径不再把 vault 外的 `index_dir` 改成 0700 | 派单卡，需重写规格 | P1-8 |
| `fix-cli-error-width-non-tty` | 非 TTY 下 CLI 报错不再被按 80 列折行 | 派单卡，需重写规格 | P1-8 |
| `wire-request-snapshot-new-paths` | extended、工作图、带工作图的 handoff 接上「每请求一份 `vault.yaml` 快照」 | 派单卡，需重写规格 | P1-8 |
| `fix-cjk-scoring-followups` | CJK 联合打分的后续：失败原因单独命名、`MEMFW_CATALOG_DB` 统一展开 `~`、catalog 链接成环时按约定报错，另做两项评估 | 派单卡，需重写规格 | P5-4 |
| `add-conversation-search-index` rev8 | 会话库的全文索引 | OpenSpec 草稿与派单卡 | P4-8 |
| `add-conversation-sort-key-and-bigram-index` | 会话搜索改用独立排序键，并给纯两字中文加两字组辅助索引 | 派单卡，需重写规格 | P4-8 |
| `add-activity-feed` phase A r3 | 只读汇总现有记录，接入 status 总览 | OpenSpec 草稿（有 proposal、spec、tasks，没有 design），需补设计 | P4-8 |
| `wire-candidates-invocation-clock`（可选） | 候选审核这一组命令认全局 `memfw --now` | 派单卡，需重写规格 | P4-8 |
| `add-experience-store` r12 | 经验库：候选 → 人审 → `experience/<id>.md`，并作为 recall 的可选来源。r11 审计未过 | OpenSpec 草稿与派单卡 | P4-4 |
| `add-skill-projection` r3 | 技能投影，叠在经验库之上 | OpenSpec 草稿与派单卡 | P4-4 |
| `decouple-kb-from-core` | 内核不再依赖知识库产品层：P0 是一道只减不增的边界守卫，之后 P1、P2a、P3a-2、P3b、P5 逐步搬包 | OpenSpec 草稿（proposal、design、P3b design、spec）与派单卡 | P3-0 |
| `fix-fleet-recall-concurrency`（D3/D4） | Fleet recall 各来源并发、各守各的截止、到点取消、名额与句柄不累积 | OpenSpec 草稿（含 `design-d3d4.md`）与派单卡 | P5-7 |
| `fix-recall-access-readonly` | 新增 `runtime.search.access_recording`（vault / sidecar / off），召回可对 vault 纯只读 | OpenSpec 草稿与派单卡 | P5-7 |
| `fix-related-semantic-rebuild` | 已有向量表的派生库可以再次语义建库 | 派单卡，需重写规格 | P5-7 |
| `add-risk-matrix-runtime-arm` | 评测工具加一条与公开运行时一致的基线臂 | 派单卡，需重写规格 | P5-7 |

并发方案中的 D3/D4 是该设计内部的编号。经验库的路由和技能投影依赖 P4-4。知识库解耦的旧设计须按当前基线复核，迁移范围待确认。

## 11. 决策与待确认项

以下为规划默认值。涉及删除、外部依赖或范围变更的操作仍需授权。

| 编号 | 决定 | 默认 |
|---|---|---|
| D1 | 0.8.4/0.8.5 是否补 tag | 不补，CHANGELOG 注明随 v0.8.6 发出 |
| D2 | PR #123/#127、远端分支 `feat/v087-mirabase-context-mcp`、`untitled.superagent` 怎么处理 | PR 处置待确认。未经授权，保留分支与文件 |
| D3 | `decouple-kb-from-core` 的范围 | 已定位草稿，复核后由维护者确认范围 |
| D4 | 是否做 `memfw dream apply` | 不做，用批量审核提吞吐 |
| D5 | 是否批准 `datasketch==2.0.0` 依赖 | 待批准。批准前 P2-3 只用现有降级路径 |
| D6 | `slot_budgets` 默认值 | 先用 `memfw eval context-usage` 收一个月数据，P5 再定 |
| D7 | Pipeline status 文件位置 | 健康检查迁到 runner 状态路径，保留一个版本的兼容写入 |
| D8 | 事件日志是否加 MAC | 1.0 前不加，记为已知限制 |
| D9 | CLI 的 hybrid/context 与 `dream list` | 排到 1.0 之后。先定「操作者算哪个 app」 |
| D10 | stepfun 是否可用 | 不用。维护者确认恢复后可作为第三评审方 |
| D11 | 活路线图以哪份为准 | 以 P0-7 产出的 `docs/ROADMAP.md` 为准 |

## 12. 已知限制

- **事件日志不防篡改**（D8）：`events.state.json` 没有 MAC 或签名。能改 vault 的人可以截断日志尾部并同步修改状态文件而不被发现。现有的检查只防崩溃和意外损坏。
- **tenant 与 app 不是安全边界**：app、tenant、clearance 都由调用方声明，CLI 默认调用者是 `operator`，clearance 缺省时不过滤。1.0 之前它们只是软分区。
- **抽取式 wiki 不经模型**：`src/memfw/wiki/` 是确定性抽取，0.5.0 的生成器与闸门两个包没有接进内核，页面格式也和新的条目不通用（P3-3 合流）。
- **溯源同步没有接线**：`src/memfw/curation/provenance_sync.py` 是纯内存库，没有运行时调用方（P1-5、P2-1）。
- **冻结验收套件的清单检查只覆盖它列出的文件**：套件里没列进 `MANIFEST.sha256` 的辅助模块改了不会被发现。

## 13. 风险

| 风险 | 发现方式 | 应对 |
|---|---|---|
| 工厂编排变成新的巨型模块 | `runtime/factory_*.py` 的行数与覆盖率 | 编排只排序与记录，业务留在原能力模块。单文件超 600 行就拆 |
| 契约定错，后面四个阶段返工 | 两家评审加映射表逐项对照 | P1-5 只定数据形状，不定行为。`ports/factory.py` 带版本号 |
| 读路径保鲜放宽成隐私口子 | 评测门硬门、P2 黑盒场景 | 隐私判定原样保留，只放宽「哈希必须相等」这一条。无事件依据一律下线 |
| 生成式 wiki 引入幻觉内容 | 引用有效率必须 100% | 两次闸门加人审。页面永不作为证据。未批准不可召回 |
| 合成题库给出假信心 | BM25S 在 v1 题库上增益为 0 | v2 题库加真实 vault 副本的抽样人工核对。改默认只看 v2 |
| 开关越积越多 | `vault.yaml` 的开关清单 | 每个开关登记「改默认条件」，P5-9 统一清理 |
| 推迟项的设计只有一处副本 | 第 10 节的清点 | 开工前把对应设计稿入库 |
| 找不回某项设计 | 清点结果 | 重写规格并走评审，不凭 change 名猜范围 |

整体回滚：每阶段结束打一个 tag。出问题的顺序是关开关，再 revert pull request，最后退回上一阶段的 tag。`vault.yaml` 保持 `schema_version: 1`。本路线图不引入不可逆的数据格式变更，唯一含迁移的是 P4-2，要求带反向步骤。

## 14. 非目标

- 不做托管服务、账号体系、云同步。跨机继续用 Tailscale 与 remote 适配器。
- 不让模型在默认路径上自动改写或落地记忆。不做会写 vault 的自动裁判。
- 不自建向量库或图数据库。不新增适配器包。
- 不追 LoCoMo 一类榜单。不做图形界面。
- 不再改写 git 历史。

# design: add-notebook-catalog-source

本文档对应 `add-notebook-catalog-source` 的 `proposal.md`、`specs/notebook-catalog/spec.md`、`specs/recall/spec.md`、`eval.md` 与 `tasks.md`（D1–D7），定义外部只读适配器包 `packages/adapters/memfw-adapter-notebook-catalog` 及其与 `runtime.recall.adapters` 的无耦合接入设计。

> **公开仓库与脱敏边界**：本文档、代码、示例配置与测试一律使用 `<snapshot-dir>`、`<vault-root>`、`https://example.invalid/nb/{id}` 与合成标题，不出现真实标题、账号、路径、主机名或凭据。

---

## 1. 架构总览与目录布局

新包位于 `packages/adapters/memfw-adapter-notebook-catalog/`，独立打包（不改动根 `pyproject.toml` 的 `[tool.uv.workspace].members` 与 `uv.lock`，与 `memfw-adapter-remote` 保持一致；`tests/conftest.py`、`scripts/memfw-red-green` 与 `tests/acceptance/run_at_ref.sh` 均自动发现 `packages/adapters/*/src`）：

```text
packages/adapters/memfw-adapter-notebook-catalog/
  LICENSE -> ../../../LICENSE
  NOTICE  -> ../../../NOTICE
  pyproject.toml                          # hatchling==1.33.0, memfw-ports==0.4.0, zero extra deps
  README.md                               # 本机配置示例、launchd 6h 定时示例、只读中转说明
  src/memfw_adapter_notebook_catalog/
    py.typed
    __init__.py                           # 导出 SPEC, factory, NotebookCatalogProvider, ...
    _ports.py                             # memfw.ports / memfw_ports 双路径导入缝
    config.py                             # 配置值对象与 fail-closed 校验（link_template / privacy）
    snapshot.py                           # 快照读写、文件锁（0700/0600）、单次原子替换
    mcp_client.py                         # 纯标准库 NDJSON MCP stdio 只读客户端
    sync.py                               # memfw-notebook-sync CLI、限速、指数退避、上限、--status
    matcher.py                            # 复用 memfw.ports.reference.recall.tokenize + CJK 双字匹配
    provider.py                           # RecallProvider + 指引行检索（新鲜度、隐私、深链接）
    fake.py                               # 回环假 MCP stdio 服务（供单元测试、验收测试与评测使用）
```

---

## 2. 宪章 §2 原则 1–11 逐条对照

| # | 原则 | 是否涉及 | 怎么满足 |
|---|---|---|---|
| 1 | **默认行为逐字节不变** | 涉及 | 适配器默认不启用；`vault.yaml` 未配置 `runtime.recall.adapters` 时，不导入适配器包，不执行任何新分支，`recall`、`memory_search`、`tools/list` 与 v0.8.0 逐字节一致。 |
| 2 | **单一写入口** | 涉及（只读边界） | 本适配器绝不写入 vault、不写 `_candidates/`、不触碰 `admit()` 之外的入库路径；本地快照是 vault 外的派生只读目录缓存，不是记忆真相。 |
| 3 | **分层** | 涉及 | 适配器包仅通过 `_ports.py` 导入 L0 `memfw.ports` / `memfw_ports`，不导入任何 `memfw` 核心内部模块；`src/memfw/` 零字面量引用本适配器包名，不增加 `tests/architecture/allowlist.py`。 |
| 4 | **小包和契约** | 涉及 | 独立外部适配器包 `memfw-adapter-notebook-catalog`，通过 `AdapterSpec(name="notebooks", kind="recall", ...)`、`factory(settings)` 与通用指引行协议接入；未来 API 支持检索正文时可整体替换，不动核心。 |
| 5 | **优先采用成熟开源** | 涉及 | 复用仓库已有 `memfw-ports==0.4.0` 与标准库组件（详见 §4 MCP 客户端选型与 §5 匹配分词选型），钉死构建后端 `hatchling==1.33.0`，零新增未审批第三方依赖。 |
| 6 | **出错时安全关闭** | 涉及 | `privacy` 缺省及一切非法值（`""`、空白、`null`、非字符串、未知词元）一律落到 `"local-private"`（默认 `public,shared` clearance 下返回 0 行）；`link_template` 非法启动即抛 `ValueError("bad_link_template")`；响应结构缺失报 `schema_mismatch` 且不替换旧快照；所有错误输出均为固定词表短码，绝不泄漏标题、命令行、路径或令牌。 |
| 7 | **嵌入版本一致** | 不涉及 | 本适配器为纯词法目录检索，不使用向量嵌入或嵌入模型。 |
| 8 | **评测诚实** | 涉及 | 匹配与排序遵循规格（不针对题目调参），默认指针源通道权重低于记忆主源以防挤出既有记忆命中；评测题库与执行由独立评测者负责，开发者不碰私人题库。 |
| 9 | **真相只有一个来源** | 涉及 | 笔记本目录真相在远端 Notebook 服务（经本地只读中转程序读取）；`<snapshot-dir>` 快照是可丢弃重建的本地派生缓存，绝不视为 vault 真相。 |
| 10 | **写入只有一个所有者** | 涉及 | `<snapshot-dir>` 唯一写者是 `memfw-notebook-sync`，通过 `<snapshot-dir>/.sync.lock` 非阻塞排他文件锁（`fcntl.flock`）强制单写者，并发写者直接退出码 `75`（`EX_TEMPFAIL`）；recall provider 严格只读。隐私判定遵循现有 clearance/`admit` 体系，不自造被 `admit-everywhere` 禁用的判定函数名。 |
| 11 | **作者不审自己的东西** | 涉及 | D7 交付前派全新上下文只读子代理做对抗自审（作为自检证据），合并前由独立审计者按「需求 → 场景 → 测试 → 指标 → 代码」逐条核对交付 SHA。 |

---

## 3. 快照格式、单写者锁、原子替换与权限

### 3.1 文件布局

在 `<snapshot-dir>` 内采用「元数据文件 + 世代编号 JSON Lines 数据文件」两段提交格式：

- `.sync.lock`（权限 `0600`）：单写者排他锁文件（`O_CREAT | O_RDWR | O_NOFOLLOW` + `fcntl.flock(LOCK_EX | LOCK_NB)`）。
- `catalog.<gen>.jsonl`（权限 `0600`，其中 `<gen>` 为十六进制随机世代 ID）：每行一个 UTF-8 紧凑 JSON 对象，表示一个笔记本及其已读取来源：
  ```json
  {"name":"notebooks/abc123","displayName":"Synthetic Title","createTime":"2026-01-01T00:00:00Z","sources":[{"name":"notebooks/abc123/sources/s1","displayName":"Intro (synthetic)","mimeType":"text/plain","state":"ACTIVE","createTime":"2026-01-01T00:01:00Z"}]}
  ```
- `meta.json`（权限 `0600`）：快照提交指针与元数据：
  ```json
  {
    "schema_version": 1,
    "synced_at": "2026-12-03T06:00:00Z",
    "notebook_count": 7,
    "source_count": 14,
    "truncated": false,
    "data_file": "catalog.<gen>.jsonl"
  }
  ```
  读取端兼容省略 `data_file` 的手工/合成快照（缺省回退到同目录 `catalog.jsonl`），并严格校验 `data_file` 为纯单层文件名（禁止 `/`、`\`、`..`、控制字符、符号链接）。

### 3.2 单次原子替换与并发安全

1. 创建/校验 `<snapshot-dir>`：拒绝符号链接目录，确保目录权限为 `0700`（`os.chmod` 覆盖 `umask`）。
2. 打开 `.sync.lock`（`O_NOFOLLOW`、`0600`）并尝试 `flock(LOCK_EX | LOCK_NB)`；冲突立即返回退出码 `75`（`EX_TEMPFAIL`），不触碰任何快照或临时文件。
3. 仅当所有分页的 `list_notebooks` 与 `list_sources` 全部拉取并完成 schema 校验后，才进入落盘阶段：
   - 在 `<snapshot-dir>` 内写临时数据文件 `.tmp-catalog-<pid>-<rand>.jsonl`（`O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW`，`0600`，`fsync`），重命名为 `catalog.<gen>.jsonl`（尚未被 `meta.json` 引用，对读端不可见）。
   - 在 `<snapshot-dir>` 内写临时元数据文件 `.tmp-meta-<pid>-<rand>.json`（`O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW`，`0600`，`fsync`）。
   - 执行**唯一一次原子提交改名**：`os.replace(tmp_meta, meta.json)`，并对目录执行 `fsync`。
   - 提交成功后清理被取代的旧 `catalog.<old_gen>.jsonl`；若此前任意步骤失败，`finally` 清理本次临时文件与未提交的 `catalog.<gen>.jsonl`，旧快照（旧 `meta.json` 与旧数据文件）逐字节不变且无临时文件残留。

### 3.3 读端一致性与缓存

- 读端先用 `O_NOFOLLOW` 读取并校验 `meta.json`，再读取 `meta["data_file"]`；拒绝符号链接与超大文件（单文件上限 32 MiB）。
- `NotebookCatalogProvider` 按 `(meta_stat.st_mtime_ns, meta_stat.st_size, meta_stat.st_ino, data_stat.st_mtime_ns, data_stat.st_size, data_stat.st_ino)` 缓存解析并预分词后的快照；每次查询均实时用 `now - synced_at` 计算 `age_hours`，绝不缓存新鲜度判定。

---

## 4. MCP Stdio 客户端选型

### 备选方案对比

| 方案 | 依赖与许可 | 评估 |
|---|---|---|
| 方案 A（选中）：纯标准库 NDJSON JSON-RPC 2.0 stdio 客户端（对齐 `memfw-adapter-ocr/mcp.py`） | Python 3.11+ 标准库（Apache-2.0，零新增外部依赖） | 根 `pyproject.toml` 与 `uv.lock` 无 `mcp` SDK；无需网络拉包与许可证审批；可内置只读工具硬白名单、8 MiB 单行上限、进程组回收与零泄漏错误处理。 |
| 方案 B（不选）：引入 PyPI `mcp` / `fastmcp` 客户端 SDK | 新增外部包及传递依赖（`httpx`、`anyio`、`sse` 等） | 触发高风险第 7 类（新增依赖），且会引入与当前离线锁文件冲突的传递依赖，同时过度复杂化只需要 4 个读方法的同步器。 |

### 协议与安全约束

- **帧格式**：行分隔 JSON（NDJSON，每条消息一行 UTF-8 JSON + `\n`），与 `src/memfw/mcp/server.py` 及 `packages/adapters/memfw-adapter-ocr/src/memfw_adapter_ocr/mcp.py` 保持一致；单行上限 `8 MiB`。
- **握手与工具白名单**：
  1. `initialize`（`protocolVersion: "2025-06-18"`）
  2. `notifications/initialized`
  3. 仅允许调用只读工具白名单 `ALLOWED_READ_TOOLS = frozenset({"list_notebooks", "list_sources", "get_notebook", "get_source"})`。同步流程只发送 `list_notebooks`（带 `pageToken` 翻页）和 `list_sources`（带 `notebook` 与可选 `pageToken` 翻页），**不调用 `tools/list`**，确保调用日志严格只含 `initialize`、`notifications/initialized`、`list_notebooks`、`list_sources`。
- **进程与凭据隔离**：
  - `subprocess.Popen(cmd, shell=False, start_new_session=True, stdin=PIPE, stdout=PIPE, stderr=DEVNULL)`（不读取也不回显子进程 stderr，防止中转程序或假服务错误中的敏感内容泄漏）。
  - 同步器本身不读取任何凭据文件或令牌环境变量。
  - 超时与退出时对整个进程组发送 `SIGTERM` → `SIGKILL` 回收，避免孤儿进程。
- **限速、退避与上限**：
  - 滑动 60 秒窗口限速器控制 `--max-rpm`（默认 `50`），每次 `tools/call` 尝试（含重试）均计数。
  - 检测到限速错误（JSON-RPC error 或 `isError: true` 中含 `429` / `RESOURCE_EXHAUSTED` / `rate_limit` / `rate limit`，大小写不敏感）时，以指数退避加抖动重试，单次调用最多重试 5 次（共 6 次尝试）；超过上限则失败并保留旧快照。
  - `--max-notebooks`（默认 `1000`）：达到上限即停止翻页，截断至上限并置 `truncated: true`，仅对保留的笔记本调用 `list_sources`。
  - 翻页环检测：重复出现相同 `nextPageToken` 立即按 `schema_mismatch` 失败关闭。
- **Schema 校验（fail-closed）**：
  - `list_notebooks` 必须返回含 `structuredContent.notebooks` 列表的对象，每项为映射且含非空字符串 `name`；`displayName` / `createTime` 若存在必须为字符串。
  - `list_sources` 必须返回含 `structuredContent.sources` 列表的对象，每项为映射且含非空字符串 `name`；`displayName` / `mimeType` / `state` / `createTime` 若存在必须为字符串。
  - 任意不满足即以固定原因码 `schema_mismatch` 退出非零，不替换旧快照。

---

## 5. 匹配与排序实现（复用 `memfw` 现有分词）

### 为什么复用 `memfw.ports.reference.recall.tokenize` + CJK 双字，而不是在适配器内拉 `jieba`

- `src/memfw/ports/reference/recall.py`（L0 `memfw-ports`，所有外部适配器合法可导入）已提供 `tokenize(text: str) -> list[str]`：执行 `NFKC + casefold()`，分离拉丁/数字词块与 CJK 单字。
- 实测本机 `jieba==0.42.1` 冷启动加载词典约 `581 ms`（且在 Python 3.14 产生 3 条 `SyntaxWarning`），在 60–1000 个笔记本规模下容易冲击 `eval.md` 的 `p95 延迟增量 <= 15 ms` 门槛；且独立 wheel 若依赖 `jieba` 会增加第三方依赖面。
- 本适配器通过 `_ports.py` 直接复用 `memfw.ports.reference.recall.tokenize`，在其输出之上构造确定性的轻量索引词项（零额外依赖、60 笔记本检索 `< 1 ms`）：
  1. **拉丁/数字词**：保留 `_ports_tokenize` 产出的所有拉丁/数字词元（小写、NFKC 归一化）。
  2. **CJK 双字（bigram）**：将 `_ports_tokenize` 连续产出的 CJK 单字拼接为连续段，长度 `>= 2` 时提取相邻双字 bigram（例如 `"机器学习"` → `{"机器", "器学", "学习"}`）；长度 `== 1` 时保留该单字，避免常见单字（`"的"`、`"一"`）在长问句中造成噪声误命中。
  3. **自然问句虚词过滤（仅查询侧，带安全兜底）**：在构建查询词项前，对常见中英文问句外壳词（如 `"我"`、`"之前"`、`"收集过"`、`"收集"`、`"关于"`、`"的"`、`"资料"`、`"笔记本"`、`"哪个"`、`"吗"` / `"have"`, `"about"`, `"where"`, `"notes"` 等）做一次候选剔除；**仅当剔除后仍有剩余有效词项时采用**，否则回退到完整查询词项，保证查询本身就是 `"收集资料"` 时仍能命中。

### 排序不变量

对每个笔记本 `nb`：
- 令 `title_hits = query_terms & nb_title_terms`，对每个来源 `s` 令 `src_hits(s) = query_terms & src_terms(s)`，`best_src_hits` 为命中权重最高的来源词项集合，`all_hits = title_hits | union(src_hits)`。
- 若 `all_hits` 为空，则不返回该笔记本（`no match` 场景返回 0 条且不进入 `degraded`）。
- 使用快照内 IDF 权重 `idf(t) = log((N + 1) / (df(t) + 1)) + 1.0` 计算：
  - `title_w = sum(idf(t) for t in title_hits)`
  - `best_src_w = sum(idf(t) for t in best_src_hits)`
  - `cov_w = sum(idf(t) for t in all_hits)`
  - `multi_src_bonus = 0.05 * min(len(matched_sources), 5)`（上限 `0.25`）
  - `score = 2.0 * title_w + 1.0 * best_src_w + 0.5 * cov_w + multi_src_bonus`
- **不变量验证**：当匹配词项集合相同时，仅标题命中得分 `2.5 * W`，仅来源命中（即便 5 个来源全命中）得分 `<= 1.5 * W + 0.25`（因 `W >= 1.0` 恒有 `2.5 * W > 1.5 * W + 0.25`），因此**标题命中严格排在仅来源命中之前**。
- `matched_sources` 按单来源命中权重降序、再按快照原顺序排列。最终按 `(-score, -len(title_hits), title.casefold(), name)` 稳定排序并截断至 `limit`。

---

## 6. 与 `runtime.recall.adapters` 的接线与「偏离」说明

### 6.1 偏离说明（依据 CONVENTIONS §2 与 DEV-PARADIGM §5.8）

`proposal.md` 写明「不改 memfw 核心代码」并注明「依赖 `wire-fleet-notes-gateway`（0.8.1）先合并，复用它确立的外部来源从 `vault.yaml` 构造 + 每源超时 + degraded 路径」。但本分支基于 `v0.8.0`（`9f8ecc93`），存在三个必须打通才能满足 `specs/recall/spec.md` 的通用扩展缺口：

1. `src/memfw/runtime/recall_adapters.py` 的 `_ENTRY_KEYS` 在 v0.8.0 仅含 `{"factory", "options", "weight", "timeout_seconds"}`，未允许可选的条目级 `"name"` 键，无法支持 `specs/recall/spec.md` 规定的「The source name defaults to `notebooks` and MAY be overridden by the adapter item's name」。
2. `RecallProvider.search()` 的 `Candidate` 契约严禁携带 `title`、`matched_sources`、`synced_at`、`url`、`stale`、`privacy`，且 `FleetCompatEngine._compat_recall` 与 `Runtime.recall` 在 v0.8.0 只把 `RecallKernel` 命中当成 `memories/<id>.md` 文件读取——任何外部目录/指引类适配器若无通用指引行扩展点，命中会被丢弃为 `unresolved`，永远无法在 `recall` 中产出 `source: "notebooks"` 的指引行。
3. 在 `FleetCompatEngine._compat_recall` 中，若未对指引类适配器的 `ProviderUnavailable` 填充 `source_unavailable:<name>`，则 `degraded` 字典与 `retrieval_health` 无法按规格一致反映 `source_unavailable:<name>`。

**保守处理方案（零硬编码、零关闭态变更）**：
- 在 `src/memfw/runtime/` 做最小、**完全适配器无关**（`src/memfw/` 中**零出现** `"notebook"`、`"notebooks"` 或任何适配器包名）的通用扩展点，不改 `src/memfw/ports/`、`src/memfw/core/`、`src/memfw/recall/`、`src/memfw/retrieval/health.py`、`admit()` 与任何已有行为：
  1. `src/memfw/runtime/recall_adapters.py`：`_ENTRY_KEYS` 允许可选 `"name"`（以 `memfw.ports.types.check_name` 校验，非法报 `RecallAdapterError("bad_name")`）；未配置 `"name"` 时 `AdapterEntry` 与传入 `factory` 的 `settings` 键集与 v0.8.0 完全一致。
  2. 鸭子类型通用指引行协议：当已加载的 `RecallProvider` 额外提供 `search_pointers(query, *, limit, budget, tenant, as_of) -> Sequence[Mapping[str, Any]]` 时：
     - 在 `FleetCompatEngine._compat_recall` 与 `Runtime.recall`/`search.py` 中将其与记忆类 `RecallProvider` 分流：不混入只读 `memories/*.md` 的 `RecallKernel`，而是以独立有界超时线程（复用 `adapter.timeout_seconds or provider_timeout`，不自动重试）执行 `available()` + `search_pointers(...)`。
     - 返回行经过与既有来源相同的 `admits(effective_clearance, row_privacy)` 校验（缺省与非法隐私一律 fail-closed 为 `"local-private"`，默认 `public,shared` clearance 下被拦截并计入 `withheld:privacy:<n>`），并剥离任何正文类键（`body`/`content`/`snippet`/`text`）。
     - 在 `_compat_recall` 融合中以 `0.5 * adapter.weight` 加入 RRF 通道（确保在默认权重 `1.0` 下，记忆主源前 10 命中永远不被挤出，同时无记忆竞争时指引行按 provider 排序完整进入 `results[:limit]`）。
     - 不可用或抛 `ProviderUnavailable` 时记入 `SourceScope(name, "unavailable", f"source_unavailable:{label}", ...)`，使 `payload["degraded"][name] = f"source_unavailable:{label}"` 且 `retrieval_health["reasons"]` 含 `f"source_unavailable:{label}"`（不新增任何 `retrieval_health` 原因码），其余来源照常返回，绝不向外抛异常。
  3. **关闭态不变量**：当 `vault.yaml` 未配置指引类适配器时，上述分流路径完全跳过，输出与 `v0.8.0` 逐字节一致。

---

## 7. 端口契约（超时 / 重试 / 取消 / 降级）与领域不变量

### 7.1 端口契约

| 端口 | 超时 | 重试 | 取消 / 资源回收 | 降级 |
|---|---|---|---|---|
| MCP stdio 子进程 (`McpStdioClient`) | 单次调用 `--call-timeout`（默认 `30s`） | 仅对明确限速错误（`429` / `RESOURCE_EXHAUSTED`）指数退避+抖动最多重试 5 次；其余错误/超时/schema 错不重试 | 守护读写线程 + 有界队列 + `start_new_session=True` + 退出/超时对进程组 `SIGTERM`→`SIGKILL` | 同步失败退出非零，保留旧快照逐字节不变且无临时文件残留 |
| `NotebookCatalogProvider.search_pointers` / `search` | 遵守 `RecallBudget.timeout_seconds`（由 `vault.yaml` `timeout_seconds` 或 `runtime.provider_timeout` 传入） | 不自动重试（纯本地只读快照） | 宿主侧有界并发信号量 + 守护线程等待剩余墙钟截止时间，超时立即返回 | 快照缺失/损坏报 `ProviderUnavailable(code="unavailable")`；超 `max_age_hours` 报 `ProviderUnavailable(code="index_stale")`；超 `stale_after_hours` 仍返回行并标 `stale: true`；`recall` 记 `source_unavailable:<name>` 且不中断其他源 |

### 7.2 领域对象与不变量（DEV-PARADIGM §4 & §5.7）

- **值对象**：`NotebookCatalogConfig`、`SnapshotMeta`、`SourceRecord`、`NotebookRecord`（均为 `frozen=True, slots=True` dataclass，构造时校验完毕，不允许半合法状态）。
- **适配器工厂**：`factory(settings: Mapping[str, Any] | None = None) -> NotebookCatalogProvider`，仅做参数校验与对象组装，不在 `factory()` 内发起任何子进程或网络 IO；由 `SPEC = AdapterSpec(name="notebooks", kind="recall", factory=factory, ...)` 显式注册，不扫描插件。
- **核心不变量**：
  1. `link_template` 非 `None` 时必须恰含 1 个 `{id}` 占位符且不含其他花括号，否则 `factory` 启动即抛 `ValueError("bad_link_template")`。
  2. `privacy` 仅接受 `"public"` / `"shared"` / `"local-private"`，缺失或任何非法值一律归一化为 `"local-private"`（构造时完成，函数命名避开 `admit-everywhere` 25 个保留名）。
  3. 任何返回指引行永不含正文类字段（`body`、`snippet`、`content`、`text`）。
  4. 任何同步 stdout/stderr/日志永不含笔记本标题、来源标题、中转命令行或令牌。
  5. `age_hours > max_age_hours` 恒报 `ProviderUnavailable(code="index_stale")`；`stale_after_hours < age_hours <= max_age_hours` 恒返回 `stale: True` 且不进 `degraded`。

---

## 8. 重大选型五问（DEV-PARADIGM §3.3）

1. **要解决什么问题？不改会怎样？**
   - 用户在外部 Notebook 中积累了大量专题资料，当前公开预览 API 仅暴露笔记本与来源标题（无正文与搜索接口）。不新增目录快照与召回适配器，agent 在 `recall` 时完全不知道用户在哪个笔记本里收集过某主题资料。
2. **有哪些可行方案？为什么选这个？**
   - 方案 A（选中）：独立外部适配器包 + 本地定时只读 MCP stdio 同步到 `0700/0600` 原子快照 + 本地只读词法召回 + `src/memfw/runtime/` 最小通用指引行分流点。零新增第三方依赖、关闭态逐字节不变、不改 `admit()` 与核心存储、查询延迟 `< 1 ms`。
   - 方案 B（不选）：查询时实时调用 MCP stdio。会造成每次 `recall` 秒级延迟、受远端限流影响且违反本地检索离线可用原则。
   - 方案 C（不选）：把笔记本目录直接 `admit` 进 vault `memories/` 或引入 `mcp` SDK + `jieba`。前者污染 L0 权威记忆且破坏真相唯一性，后者引入未审批依赖且 `jieba` 冷启动 `~581 ms` 超出延迟预算。
3. **请求和数据具体经过哪些步骤？状态存在哪里？**
   - 同步路径：`memfw-notebook-sync` → 校验目录 `0700` 与非阻塞 `.sync.lock` → 启只读 MCP stdio 子进程 → `initialize` / `notifications/initialized` → 限速翻页 `list_notebooks`（截断至 `--max-notebooks`）→ 逐本翻页 `list_sources` → 全量 schema 校验 → 写临时文件并 `fsync` → 单次 `os.replace(tmp_meta, meta.json)` 提交 → 清理旧世代文件。状态仅存在于 `<snapshot-dir>`（vault 外部，可删可重建）。
   - 召回路径：`vault.yaml` `runtime.recall.adapters` → `recall_adapters.load_adapters` 调用 `factory(settings)` → `recall` 调用 `provider.available()` 与 `provider.search_pointers(...)` → 校验 `stat` 缓存与实时 `age_hours` → 匹配并按标题优先排序 → 宿主按 `clearance` 二次过滤并剥离正文键 → RRF 融合并附 `retrieval_health`。
4. **哪里可能失败？失败后怎么发现、恢复或停下来？**
   - 并发同步冲突 → 非阻塞锁立即退出 `75`（`EX_TEMPFAIL`），首个同步不受影响。
   - 中途 MCP 报错 / `schema_mismatch` / 超时 / 限速超 5 次重试 → 进程组清理、删除临时文件、旧快照逐字节保留、stderr 仅输出固定短码（零泄漏）。
   - 快照缺失/损坏/超过 `max_age_hours` → `provider` 抛 `ProviderUnavailable(code="unavailable" | "index_stale")`，`recall` 在 `degraded` 与 `retrieval_health` 报告 `source_unavailable:<name>`，其余来源照常返回。
   - 配置非法（如坏 `link_template`）→ `factory` 加载时抛 `ValueError("bad_link_template")` 立即失败关闭；隐私配置非法 → 静默收敛为 `"local-private"` 在默认 clearance 下拒放。
5. **用什么测试来验证？结果能证明什么？还有什么没验证？**
   - 单元测试（TDD 红→绿）覆盖配置校验与隐私边界、MCP stdio 分页/只读白名单/并发锁 75/原子保留/schema 校验/限速重试/上限截断/状态与零泄漏、Latin+CJK 匹配排序/新鲜度与不可用映射/深链接/关闭态逐字节不变、回环假服务 `fake.py`、架构分层与脱敏扫描。
   - 已验证：在回环假 MCP stdio 服务与合成快照下的全套协议、并发、安全与集成行为。
   - 未验证：真实只读中转程序与真实远端 Notebook API 的线上认证、真实网络限流与真实语料检索质量（留待独立评测与 R2/R3 本机上线验证）。

# design: add-notebook-catalog-source

本文档对应 `add-notebook-catalog-source` 的 `proposal.md`、`specs/notebook-catalog/spec.md`、`specs/recall/spec.md`、`eval.md` 与 `tasks.md`（D1–D9），定义外部只读适配器包 `packages/adapters/memfw-adapter-notebook-catalog` 及其通过两项最小核心改动接入 `runtime.recall.adapters` 的设计边界。

> **公开仓库与脱敏边界**：本文档、代码、示例配置与测试一律使用 `<snapshot-dir>`、`<vault-root>`、`<relay-command>`、`<python-bin>`、`https://example.invalid/nb/{id}` 与合成标题，不出现真实标题、账号、路径、主机名或凭据。

---

## 1. 架构总览与目录布局

新包位于 `packages/adapters/memfw-adapter-notebook-catalog/`，独立打包（不改动根 `pyproject.toml` 的 `[tool.uv.workspace].members` 与 `uv.lock`。仓库根执行 `uv build --wheel --package memfw-adapter-notebook-catalog` 找不到这个包；已验证的命令是 `uv build --wheel --out-dir <dir> packages/adapters/memfw-adapter-notebook-catalog`。`tests/conftest.py`、`scripts/memfw-red-green` 与 `tests/acceptance/run_at_ref.sh` 均自动发现 `packages/adapters/*/src`）：

```text
packages/adapters/memfw-adapter-notebook-catalog/
  LICENSE -> ../../../LICENSE
  NOTICE  -> ../../../NOTICE
  pyproject.toml                          # hatchling==1.33.0, memfw-ports==0.4.0, zero extra deps
  README.md                               # 本机配置示例、launchd 6h 定时示例、降级码表与 D9 升级说明
  src/memfw_adapter_notebook_catalog/
    py.typed
    __init__.py                           # 导出 SPEC, factory, NotebookCatalogProvider, ...
    _ports.py                             # memfw.ports / memfw_ports 双路径导入缝
    config.py                             # 配置值对象、fail-closed 校验与共用测试时钟 resolve_testing_now
    snapshot.py                           # 快照读写、文件锁（0700/0600）、单次原子替换
    mcp_client.py                         # 纯标准库 NDJSON MCP stdio 只读客户端（双工具硬白名单）
    sync.py                               # memfw-notebook-sync CLI、限速、退避、上限、--status、--now
    matcher.py                            # 复用 memfw.ports.reference.recall.tokenize + CJK 双字匹配
    provider.py                           # RecallProvider + 指引行检索（新鲜度、隐私、深链接）
    fake.py                               # 回环假 MCP stdio 服务（供单元测试、验收测试与评测使用）
```

---

## 2. 宪章 §2 原则 1–11 逐条对照

| # | 原则 | 是否涉及 | 怎么满足 |
|---|---|---|---|
| 1 | **默认行为逐字节不变** | 涉及 | 适配器默认关闭；`vault.yaml` 未配置 `runtime.recall.adapters` 时，`load_adapters_isolated` 返回 `((), ())`，不导入本适配器包，不执行任何指引行或降级隔离分支，兼容 `recall`、`memory_search` 与 `tools/list` 与 `release/0.8.1` 基线逐字节一致。 |
| 2 | **单一写入口** | 涉及（只读边界） | 本适配器绝不写入 `<vault-root>`、不写 `memories/` 或 `_candidates/`、不触碰 `admit()` 之外的入库路径；`<snapshot-dir>` 是 vault 外部的可丢弃派生只读目录缓存，不是记忆真相。 |
| 3 | **分层** | 涉及 | 适配器包仅通过 `_ports.py` 导入 L0 `memfw.ports` / `memfw_ports` 与 Python 标准库，不导入任何 `memfw` 核心内部模块；`src/memfw/` 零字面量引用本适配器包名或 `"notebooks"`，不增加 `tests/architecture/allowlist.py`。 |
| 4 | **小包和契约** | 涉及 | 独立外部适配器包 `memfw-adapter-notebook-catalog`，通过 `AdapterSpec(name="notebooks", kind="recall", ...)`、`factory(settings)` 与通用指引行协议接入；未来远端 API 支持正文或搜索时可整体替换实现而不动核心。 |
| 5 | **优先采用成熟开源** | 涉及 | 复用仓库已有 `memfw-ports==0.4.0` 与标准库组件（详见 §4 MCP 客户端选型与 §5 分词选型），钉死构建后端 `hatchling==1.33.0`，零新增未审批第三方依赖。 |
| 6 | **出错时安全关闭** | 涉及 | `privacy` 仅认精确匹配的 `"public"` / `"shared"` / `"local-private"`，其余所有值（缺失、空串、纯空白、`null`、非字符串、`"SHARED"`、带首尾空白、别名 `"fleet"`、未知值）一律落到 `"local-private"`（默认 `public,shared` clearance 下返回 0 行）；`snapshot_dir` 无效时加载不抛错、召回时统一降级且不回显配置值；`link_template` 非法加载即抛 `ValueError("bad_link_template")` 并仅降级 `notebooks`；响应结构缺失报 `schema_mismatch` 且保留旧快照；工具层 `isError: true` 按失败处理；零日志文件；服务端 stderr 最多输出 1 行字节数+退出码摘要，绝不透传原文或泄漏标题、命令行、路径、令牌。 |
| 7 | **嵌入版本一致** | 不涉及 | 本适配器为纯词法目录检索，不使用向量嵌入或嵌入模型。 |
| 8 | **评测诚实** | 涉及 | 匹配与排序遵循规格（不针对题目调参），指引行通道按独立只读指引路径合并，不改记忆排序；评测题库与执行由独立评测者负责，开发者不碰私人题库。 |
| 9 | **真相只有一个来源** | 涉及 | 笔记本目录真相在远端 Notebook 服务（仅经本地只读中转程序读取）；`<snapshot-dir>` 快照是可丢弃重建的本地派生缓存，绝不视为 vault 真相。 |
| 10 | **写入只有一个所有者** | 涉及 | `<snapshot-dir>` 唯一写者是 `memfw-notebook-sync`，在**启动 MCP 服务端之前**先获取 `<snapshot-dir>/.sync.lock` 非阻塞排他文件锁（`fcntl.flock`），并发写者立即以退出码 `75`（`EX_TEMPFAIL`）退出且不启动服务端、不碰快照；recall provider 严格只读。隐私过滤复用宿主既有 clearance/`admit` 体系，不自造被 `admit-everywhere` 禁用的判定函数名。 |
| 11 | **作者不审自己的东西** | 涉及 | D7 交付前派全新上下文只读子代理做对抗审查（作为自检证据），合并前由独立审计者（R1）按「需求 → 场景 → 测试 → 指标 → 代码」及 D9 升级说明逐条核对交付 SHA。 |

---

## 3. 快照格式、单写者锁、原子替换与权限

### 3.1 文件布局

在 `<snapshot-dir>` 内采用「元数据文件 + 世代编号 JSON Lines 数据文件」两段提交格式：

- `.sync.lock`（权限 `0600`）：单写者排他锁文件（`O_CREAT | O_RDWR | O_NOFOLLOW` + `fcntl.flock(LOCK_EX | LOCK_NB)`）。
- `catalog.<gen>.jsonl`（权限 `0600`，`<gen>` 为十六进制随机世代 ID）：每行一个 UTF-8 紧凑 JSON 对象，表示一个笔记本及其已读取来源：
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
  读取端兼容省略 `data_file` 的合成快照（缺省回退到同目录 `catalog.jsonl`），并严格校验 `data_file` 为纯单层文件名（禁止 `/`、`\`、`..`、控制字符、符号链接）。

### 3.2 启动前拿锁、单次原子替换与权限

1. 创建/校验 `<snapshot-dir>`：拒绝符号链接目录，确保目录权限为 `0700`（`os.chmod` 覆盖 `umask`）。
2. **先拿锁再启动服务端**：打开 `.sync.lock`（`O_NOFOLLOW`、`0600`）并尝试 `flock(LOCK_EX | LOCK_NB)`；拿不到锁立即以退出码 `75`（`EX_TEMPFAIL`）退出，**绝不启动 MCP 服务端**，不触碰任何快照或临时文件。
3. 仅当所有分页的 `list_notebooks` 与 `list_sources` 全部拉取并完成 schema 校验后，才进入落盘阶段：
   - 在 `<snapshot-dir>` 内写临时数据文件 `.tmp-catalog-<pid>-<rand>.jsonl`（`O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW`，`0600`，`fsync`），重命名为 `catalog.<gen>.jsonl`（尚未被 `meta.json` 引用，对读端不可见）。
   - 在 `<snapshot-dir>` 内写临时元数据文件 `.tmp-meta-<pid>-<rand>.json`（`O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW`，`0600`，`fsync`）。
   - 执行**唯一一次原子提交改名**：`os.replace(tmp_meta, meta.json)`，并对目录执行 `fsync`。
   - 目录下所有普通文件（快照数据文件、`meta.json`、`.sync.lock`、临时文件）权限均为 `0600`。
   - 提交成功后清理被取代的旧 `catalog.<old_gen>.jsonl`；若此前任意步骤失败，`finally` 清理本次临时文件与未提交的 `catalog.<gen>.jsonl`，旧快照逐字节不变且无临时文件残留。

### 3.3 读端一致性与缓存

- 读端先用 `O_NOFOLLOW` 读取并校验 `meta.json`，再读取 `meta["data_file"]`；拒绝符号链接与超大文件（单文件上限 32 MiB）。在同步器原子切换世代（`os.replace(tmp_meta, meta.json)` + 清理旧 `catalog.<old_gen>.jsonl`）的并发窗口内，读端通过 `read_snapshot_meta_and_stat_key` 检测到 `data_file` 缺失（`FileNotFoundError`）或世代变更时执行**单次重试**（重新读取最新 `meta.json` 与对应 `data_file`），避免无谓的瞬态 `unavailable`。
- `NotebookCatalogProvider` 按 `(meta_stat.st_mtime_ns, meta_stat.st_size, meta_stat.st_ino, data_stat.st_mtime_ns, data_stat.st_size, data_stat.st_ino)` 缓存解析并预分词后的快照；每次查询均实时以 `now - synced_at` 计算 `age_hours`（不看文件 mtime，绝不缓存新鲜度判定）。

---

## 4. MCP Stdio 客户端选型、中转契约与零泄漏输出

### 4.1 备选方案对比

| 方案 | 依赖与许可 | 评估 |
|---|---|---|
| 方案 A（选中）：纯标准库 NDJSON JSON-RPC 2.0 stdio 客户端（对齐 `memfw-adapter-ocr/mcp.py`） | Python 3.11+ 标准库（Apache-2.0，零新增外部依赖） | 根 `pyproject.toml` 与 `uv.lock` 无 `mcp` SDK；无需新增依赖与许可证审批；可内置双工具只读硬白名单、8 MiB 单行上限、stderr 字节计数排空线程、进程组回收与零泄漏错误处理。 |
| 方案 B（不选）：引入 PyPI `mcp` / `fastmcp` 客户端 SDK | 新增外部包及传递依赖（`httpx`、`anyio`、`sse` 等） | 引入新增依赖风险并与离线锁文件冲突，且过度复杂化只需要 2 个只读分页工具的同步器。 |

### 4.2 钉死的中转契约（Relay Contract）

真实只读中转程序与回环假服务 `memfw_adapter_notebook_catalog.fake` 严格按以下契约通信：

| 工具 | 入参 | 出参（`structuredContent`） |
|---|---|---|
| `list_notebooks` | `filter`（可选，字符串）、`pageSize`（整数，`<= 100`）、`pageToken`（可选，第一页不带） | `notebooks`：列表，每项至少有非空字符串 `name`（`notebooks/<id>`），可带 `displayName`、`createTime`；`nextPageToken`（可选） |
| `list_sources` | `parent`（必填，格式 `notebooks/{id}`）、`pageSize`（整数，`<= 100`）、`pageToken`（可选，第一页不带） | `sources`：列表，每项至少有非空字符串 `name`，可带 `displayName`、`mimeType`、`state`、`createTime`；`nextPageToken`（可选） |

- **分页令牌**：下一页键只认 `nextPageToken`；缺失或为空串时停止分页，否则原样作为下一次调用的 `pageToken` 传回；检测到重复 `nextPageToken` 立即按 `schema_mismatch` 失败。
- **消息与工具硬白名单**：
  - 允许发出的协议消息仅限：`initialize`（`protocolVersion: "2025-06-18"`）、`notifications/initialized`、`tools/list`、`ping`。
  - 允许发出的 `tools/call` 工具硬白名单严格为 **`ALLOWED_READ_TOOLS = frozenset({"list_notebooks", "list_sources"})`**。
  - **禁止调用 `get_notebook`、`get_source` 及一切写类工具**（客户端层强制拦截，同步流程也仅调用 `list_notebooks` 和 `list_sources`）。

### 4.3 工具层失败、限速、上限与 Schema 校验

- **工具层失败**：JSON-RPC error 或 `isError: true` 的工具结果均视为调用失败，**绝不当作「0 个笔记本」或「0 个来源」**。非限速失败或重试耗尽后同步以非零码退出，保留旧快照逐字节不变。
- **限速与退避**：
  - 任意 60 秒滑动窗口内，`tools/call` 发出次数（含重试）不超过 `--max-rpm`（默认 `50`）。
  - JSON-RPC error 或 `isError: true` 工具结果的错误文本、结果文本或 `data` 中包含 `429` 或 `RESOURCE_EXHAUSTED`（大小写不敏感）时判定为限速，按带抖动指数退避重试，单次调用 1 次初始 + 最多 5 次重试（共不超过 6 次尝试）。
- **上限截断**：笔记本数达到 `--max-notebooks`（默认 `1000`）立即停止 `list_notebooks` 分页，保留按服务端顺序的前 `--max-notebooks` 个笔记本并仅对它们调用 `list_sources`，元数据记 `truncated: true`。
- **未知响应形状**：缺 `structuredContent.notebooks` / `structuredContent.sources`，或任意项缺非空字符串 `name`，按固定原因码 `schema_mismatch` 失败关闭，不替换旧快照。

### 4.4 服务端 stderr、零日志文件与 `--json` 输出

- **零日志文件**：`memfw-notebook-sync` 绝不写任何日志文件，仅输出到 stdout 与 stderr。
- **服务端 stderr 摘要**：子进程启动时将 `stderr=subprocess.PIPE`，由后台排空线程逐块读取并**只累加字节数、绝不缓冲或存储任何原文**；绝不原样透传服务端 stderr。同步结束时（无论成功或失败），当服务端 stderr 字节数 `> 0` 或服务端退出码非零时，最多在同步自身的 stderr 输出一行固定格式摘要：
  ```text
  server_stderr: bytes=<N> exit_code=<rc>
  ```
- **错误输出格式**：
  - 带 `--json` 时，所有成功结果和错误都以单个 JSON 对象输出到 **stdout**：失败时输出 `{"ok": false, "reason": "<code>"}`（例如 `{"ok": false, "reason": "schema_mismatch"}`）；成功时输出 `{"ok": true, "schema_version": 1, ...}`。
  - 不带 `--json` 时，错误信息以 `error: <code>` 写到 stderr。
  - stdout 与 stderr 均绝不出现笔记本标题、来源标题、服务端命令行或令牌；同步器本身不读取任何凭据文件或令牌环境变量。
- **进程回收**：`subprocess.Popen(cmd, shell=False, start_new_session=True, stdin=PIPE, stdout=PIPE, stderr=PIPE)`，超时或退出时向整个进程组发送 `SIGTERM` → `SIGKILL` 回收，避免孤儿进程。

---

## 5. 共用测试时钟（`resolve_testing_now`）

依据 `specs/notebook-catalog/spec.md` 与 `specs/recall/spec.md`（对齐 CONVENTIONS §6.2），同步与召回共用 `config.py` 中的同一个解析函数 `resolve_testing_now(...)`：

- **双条件门控**：仅当环境变量 `MEMFW_TESTING=1` **同时**配合测试时间来源时才生效：
  1. `memfw-notebook-sync`（含普通同步与 `--status --json`）：读取命令行参数 `--now <ISO-8601>`（通过 `resolve_testing_now(cli_now=parsed.cli_now, env_var=None, env=os.environ)`）。
  2. `NotebookCatalogProvider`（新鲜度判定 `stale_after_hours` / `max_age_hours`）：读取环境变量 `MEMFW_TEST_NOW=<ISO-8601>`（通过 `resolve_testing_now(env_var="MEMFW_TEST_NOW")`）。
- **单设不生效**：未设 `MEMFW_TESTING=1` 时，即使传了 `--now` 或设了 `MEMFW_TEST_NOW` 也完全忽略，照常使用系统 UTC 时钟；只设 `MEMFW_TESTING=1` 而未提供时间值同样使用系统 UTC 时钟。生产配置绝不设置 `MEMFW_TESTING`。
- **严格解析**：启用时由 `parse_iso_utc_strict` 严格校验带时区的 ISO-8601 字符串并归一化为 UTC；`memfw-notebook-sync` 在参数校验阶段即检查非法 `--now` 并以 `bad_args`（退出码 `2`）失败关闭。

---

## 6. 匹配与排序实现（复用 `memfw` 现有分词）

### 6.1 复用 `memfw.ports.reference.recall.tokenize` + CJK 双字

- `src/memfw/ports/reference/recall.py`（L0 `memfw-ports`，所有外部适配器合法可导入）已提供 `tokenize(text: str) -> list[str]`：执行 `NFKC + casefold()`，分离拉丁/数字词块与 CJK 单字。
- 本适配器不另引入 `jieba`（避免新增第三方依赖及约 `581 ms` 冷启动词典开销），通过 `_ports.py` 直接复用 `memfw.ports.reference.recall.tokenize`，在其上构建纯本地、零网络调用的轻量词法索引（60 本规模检索 `< 1 ms`）：
  1. **拉丁/数字词**：保留所有归一化后的拉丁/数字词元，不区分大小写。
  2. **CJK 双字（bigram）**：将连续 CJK 单字拼接为段，长度 `>= 2` 时提取相邻双字（如 `"机器学习"` → `{"机器", "器学", "学习"}`）；长度 `== 1` 时保留单字，兼顾单字查询与长问句抗噪。
  3. **自然问句虚词安全回退（仅查询侧）**：对常见中英文问句外壳词做候选剔除，仅当剔除后仍有有效词项时采用，否则回退完整查询词项。

### 6.2 排序不变量

对每个笔记本 `nb`：
- 令 `title_hits = query_terms & nb_title_terms`，对每个来源 `s` 令 `src_hits(s) = query_terms & src_terms(s)`，`best_src_hits` 为命中权重最高的来源词项集合，`all_hits = title_hits | union(src_hits)`。
- 若 `all_hits` 为空，不返回该笔记本（无命中时返回 0 行且不进 `degraded`）。
- 使用快照内 IDF 权重 `idf(t) = log((N + 1) / (df(t) + 1)) + 1.0` 计算：
  - `title_w = sum(idf(t) for t in title_hits)`
  - `best_src_w = sum(idf(t) for t in best_src_hits)`
  - `cov_w = sum(idf(t) for t in all_hits)`
  - `multi_src_bonus = 0.05 * min(len(matched_sources), 5)`（上限 `0.25`）
  - `score = 2.0 * title_w + 1.0 * best_src_w + 0.5 * cov_w + multi_src_bonus`
- **标题优先不变量**：当命中词集合相同时，仅笔记本标题命中得分 `2.5 * W`，仅来源标题命中（即便 5 个来源全命中）得分 `<= 1.5 * W + 0.25`（因 `W >= 1.0` 恒有 `2.5 * W > 1.5 * W + 0.25`），因此**笔记本标题命中严格排在仅来源命中之前**。
- `matched_sources` 按单来源命中权重降序、再按快照原顺序排列（仅标题命中时为空列表 `[]`）。最终按 `(-score, -len(title_hits), title.casefold(), name)` 稳定排序并截断至 `limit`。

---

## 7. 两项核心改动的精确边界、偏离说明与 `release/0.8.1` 基线对齐

本 change 严格将核心修改限制在 `proposal.md` 批准的两项最小核心改动内，且 `src/memfw/` 中**零出现** `"notebook"`、`"notebooks"` 或适配器包名，完全适配器无关；不动 `src/memfw/ports/`、`src/memfw/core/`、`src/memfw/recall/`、`src/memfw/retrieval/health.py`、`admit()` 及任何存储/写入路径。

### 7.1 改动文件与函数清单

| 文件 | 涉及函数 / 符号 | 所属核心改动 | 职责与边界 |
|---|---|---|---|
| `src/memfw/runtime/recall_adapters.py` | `_ENTRY_KEYS`（支持 `timeout_s`）、`FailedAdapter`、`parse_entries_isolated`、`load_adapters_isolated` | 核心改动 (b) + 配置对齐 | `_ENTRY_KEYS` 接受每源超时字段 `timeout_s`（正有限数，未填时回退至默认每源超时）；新增不可变数据结构 `FailedAdapter`、逐项解析函数 `parse_entries_isolated` 与逐项隔离加载函数 `load_adapters_isolated`，单条适配器配置非法、导入失败、重名/保留名冲突或 `factory()` 抛错时仅记录为 `FailedAdapter`，绝不中断其余健康适配器与 `memory` 加载。 |
| `src/memfw/runtime/runtime.py` | `_sanitize_pointer_row`、`_PointerAdapterHandle`、`_invoke_pointer_adapter`、`_start_pointer_adapter`、`_run_pointer_adapter`、`_pointer_degraded_code`、`recall_adapters_isolated`、`build_recall_kernel`、`recall` | 核心改动 (a) + (b) | `_sanitize_pointer_row` 强制校验指引行精确字段白名单并剥离/禁止全部正文字段；`_start_pointer_adapter` / `_PointerAdapterHandle.collect` / `_invoke_pointer_adapter` / `_run_pointer_adapter` 复用 `0.8.1` 的 `BoundedGatewayRunner` 有界并发与 `wiring.timeout_for` 每源超时预算并行执行指引类外部来源，经 `_pointer_degraded_code` 将不可用/饱和（`source_busy:`）/超时/运行时报错收敛为每源降级；`recall_adapters_isolated` 缓存隔离加载结果；`build_recall_kernel` 将指引类与失败适配器排除出记忆 `RecallKernel`；`recall` 汇总记忆行、指引行与每源降级。 |
| `src/memfw/runtime/fleet_compat.py` | `_compat_recall` | 核心改动 (a) + (b) | 兼容 `recall` 走 `release/0.8.1` 的外部来源并行路径：在 `ensure_index` 之前即通过 `BoundedGatewayRunner` 与 `wiring.timeout_for` 启动笔记与指引类外部来源，遵守 `wiring.adapter_mode` 与规范的 `scope_rows` 顺序（`memory -> notes -> conversations -> pointer/failed adapters`）；指引行按 `okf.privacy` 走既有 clearance 过滤后直接进入 `results`，**不走 ref 路径、不计入 `output_meta.withheld`**；任何外部来源加载失败、饱和、不可用、超时或运行时报错只记入 `degraded` 与 `retrieval_health.reasons`，记忆行与其他健康来源照常返回，不回显任何配置值，无异常逸出。 |
| `src/memfw/runtime/search.py` | `_search_two_stage` | 核心改动 (a) 保守兜底（见 §7.6） | 对无记忆 `id` 键的指引行加 `KeyError: 'id'` 防护，避免两阶段搜索后处理崩溃。 |
| `src/memfw/cli.py` | `_echo_search_results` | 核心改动 (a) 保守兜底（见 §7.6） | CLI 展示结果时对无 `id` 键的指引行使用 `id` 回退展示，避免终端输出崩溃。 |

### 7.2 核心改动 (a)：指引行精确字段集合

`_sanitize_pointer_row` 与 `_compat_recall` 强制执行指引行字段白名单，每条指引行**仅允许**包含以下字段：

| 字段 | 类型 / 值 | 说明 |
|---|---|---|
| `source` | `str` | 配置项 `source: notebooks`。包自己报的名字不算。 |
| `title` | `str` | 笔记本标题 |
| `matched_sources` | `list[str]` | 命中的来源标题列表（无来源命中时为 `[]`） |
| `synced_at` | `str` | 快照元数据里的 UTC ISO-8601 `synced_at` |
| `stale` | `bool` | 是否超过 `stale_after_hours` |
| `score` | `float` | 提供者原始分。RRF 只做排序，不写进这一字段，也没有 `rrf_score`。 |
| `okf.privacy` | `str` | 位于 `row["okf"]["privacy"]`，与记忆行一致，值为 `"public"` / `"shared"` / `"local-private"` |
| `url` | `str`（可选） | **仅**在配置了 `link_template` 时出现，否则键不存在 |

- **零正文字段**：显式禁止并剥离 `snippet`、`body`、`text`、`content`、`full_text`、`excerpt` 及任何非白名单的内容承载字段。
- **不走 ref / 不进 `withheld`**：指引行不经过 `memories/<id>.md` ref 解析，也不计入 `output_meta.withheld`（无论 clearance 是否拦截，`output_meta.withheld` 与未配置适配器时同一查询保持一致）。

### 7.3 核心改动 (b)：模块无法导入时的钉死键名与完整降级码映射

当外部适配器配置项在加载阶段失败时，`degraded` 的键按下面的顺序取，不把厂商包名写进核心：

1. 公开来源名是适配器 `SPEC.source_name`。配置里的 `source` 可以省略；省略时健康适配器以声明名运行，不是 `adapter_<index>`。写了就必须与声明一致，否则该项 `degraded["adapter_<index>"] = "config_error"`，不调用提供者，记忆行照常返回。配置不能把来源改名。没有 `SPEC.source_name` 时身份一律是 `adapter_<index>`，不使用提供者自报名或 `options.label`：写了 `source` 也只作标注，白名单只按这个身份放行，不得冒充 `manual` 等内建来源名。加载失败时，模块无法导入的项以配置里写的 `source` 作为 `degraded` 键（见第 2、3 条；形如 `adapter_<n>` 的 `source` 不作键，回落到本项自己的 `adapter_<index>`，不挤掉第 n 项），其余未声明名一律是 `adapter_<index>`。提供者自报 `manual` 且不写 `source` 时只降级该项，记忆行照常返回。
2. 写了 `source: notebooks` 且模块无法导入时，键是 `notebooks`，原因里同时有 `source_unavailable:notebooks` 和 `source_error:notebooks`，记忆行照常返回。
3. 模块无法导入且没有可用声明名：只降级该项，键为配置里写的 `source`（非保留名，且不形如 `adapter_<n>`）；没写可用 `source`、或 `source` 形如 `adapter_<n>` 时，键为本项的 `adapter_<index>`。这不是整请求 `config_error`，记忆行照常返回。不回显模块名或配置值。自报 `name: notebooks` 而没有 `SPEC.source_name` 不能取得 `notebooks`。
4. `weight` / `timeout_s` 无法转成有限数时，只降级这一项，原因码是 `bad_weight` 或 `bad_timeout`，不回显原值。
5. 调用方来源白名单非空且不含声明名时，不加载该项，不调用提供者，不产生该来源的行，`degraded` 和 `reasons` 里也没有它。这是授权排除，不是故障。空白名单表示不限制。`' notebooks '` 走现有解析，去掉空白后等于 `notebooks`。
6. CLI `two_stage` 和默认 `fts` 搜索不注入指引行。指引行只出现在兼容 MCP `recall`。

完整的 `notebooks` 降级码表（与包 `README.md` 逐项一致，不新增 0.8.1 之外的 `retrieval_health` 原因码类型）：

| 触发情形 | `degraded` 键值对 | `retrieval_health.reasons` 包含 | 返回行为 |
|---|---|---|---|
| `snapshot_dir` 无效（缺省/`null`/空串/纯空白/非字符串）或快照缺失/不可读/损坏 | 兼容 `recall` 中 `degraded["notebooks"] = "source_unavailable:notebooks"`（`Runtime.recall` 两阶段内部 `pointer_degraded` 中记录 `"unavailable"`） | `source_unavailable:notebooks` | 加载不抛错；召回返回记忆行，无 `notebooks` 行，不回显配置值 |
| 快照太旧（`age_hours > max_age_hours`） | `degraded["notebooks"] = "unavailable:index_stale"` | `source_unavailable:notebooks` | 返回记忆行，无 `notebooks` 行 |
| 有界并发执行器饱和（`BoundedGatewayRunner` 队列满） | `degraded["notebooks"] = "source_busy:notebooks"` | `source_unavailable:notebooks`、`source_busy:notebooks` | 返回记忆行，无 `notebooks` 行 |
| 每源超时（超过 `timeout_s` / `wiring.timeout_for` 默认超时） | `degraded["notebooks"] = "source_timeout:notebooks"` | `source_unavailable:notebooks`、`source_timeout:notebooks` | 返回记忆行，无 `notebooks` 行 |
| Provider 运行时异常 | `degraded["notebooks"] = "source_error:notebooks"` | `source_unavailable:notebooks`、`source_error:notebooks` | 返回记忆行，无 `notebooks` 行，无异常逸出 |
| 加载失败且模块可导入（如 `bad_link_template`） | `degraded["notebooks"] = "source_error:notebooks"` | `source_unavailable:notebooks`、`source_error:notebooks` | 返回记忆行，无 `notebooks` 行，不回显模板或配置值 |
| 模块无法导入且没有 `SPEC.source_name` | `degraded["adapter_<index>"] = "source_error:adapter_<index>"`（例如 `adapter_0`） | `source_unavailable:adapter_<index>`、`source_error:adapter_<index>` | 只降级该项，记忆行照常返回。不是整请求 `config_error`。不回显模块名或配置值 |
| 快照变旧但未过期（`stale_after_hours < age_hours <= max_age_hours`） | 不进入 `degraded` | 不含 `source_unavailable:notebooks` | 正常返回匹配指引行且每行标 `stale: true` |

### 7.4 为什么未配置外部来源的 vault 逐字节不变

- 当 `vault.yaml` 不含 `runtime.recall.adapters`（或列表为空）时：`parse_entries` 返回 `()`，`load_adapters_isolated` 直接返回 `((), ())`，不导入任何外部包；
- `build_recall_kernel` 构造与基线完全相同的 FTS / hybrid 记忆内核；
- `_compat_recall` 中指引适配器列表与失败适配器列表均为空，跳过 `_start_pointer_adapter`、`_sanitize_pointer_row` 与失败降级合并分支；
- `tools/list` 不新增、不修改、不删除任何工具定义。
- 因此，未配置适配器的 vault 在兼容 `recall` 与 `tools/list` 上的响应与基线逐字节一致。

### 7.5 核心改动 (b) 对已有其他外部来源的行为变化（对应 D9 升级说明）

- **改动前**：`runtime.recall.adapters` 中任意一个外部适配器加载失败时，`load_adapters` 抛出的 `RecallAdapterError` 会导致整个 `memory` 来源构造失败并整体降级（`degraded` 出现 `memory`，返回 0 条记忆行）。
- **改动后**：`load_adapters_isolated` 逐项捕获加载失败，只把出错的适配器记进 `degraded`（可导入且声明了 `SPEC.source_name` 时按声明名，否则按 `adapter_<index>`）与 `retrieval_health.reasons`；`memory` 与其余健康的外部适配器照常返回结果，不抛未捕获异常，也不回显任何配置值。
- 未配置 `runtime.recall.adapters` 的 vault 完全不受影响。该变化在 `packages/adapters/memfw-adapter-notebook-catalog/README.md` 与根 `CHANGELOG.md` 的升级说明中均有明确记录。

### 7.6 偏离说明与 `release/0.8.1` 基线对齐

- **超出 (a)(b) 最小补丁的保守兜底（偏离）**：
  - `src/memfw/runtime/search.py`（`_search_two_stage`）与 `src/memfw/cli.py`（`_echo_search_results`）在原有代码路径中假定每条检索结果都有记忆 `id` 键；由于指引行按规格严格不包含 `id`，必须补充只读 `KeyError: 'id'` 防护与展示回退。两处修改均仅在结果行缺少 `id` 时生效，对普通记忆行与未配置适配器的 vault 零影响。
  - `src/memfw/runtime/recall_adapters.py` 的 `_ENTRY_KEYS` 保留既有 `timeout_seconds` 的同时接受规格要求的 `timeout_s`，以同时兼容既有配置与 `specs/recall/spec.md`。
- **`release/0.8.1` 基线对齐（已完成）**：
  - 已通过 `git merge --no-ff ffa201ea`（提交 `bd82450e`）干净合入 `release/0.8.1`（含 `wire-fleet-notes-gateway`）；三处冲突（`recall_adapters.py`、`fleet_compat.py`、`runtime.py`）均以 0.8.1 笔记网关路径为准解决，并随后在 `43c93aa6` 将指引类外部来源完整接入 0.8.1 的 `BoundedGatewayRunner`、`wiring.adapter_mode`、`wiring.timeout_for` 与规范 `scope_rows` 顺序，且通过 0.8.1 全部 13 份关闭态金样（及 2 份 notes 扩展金样）逐字节比对。

---

## 8. 端口契约（超时 / 重试 / 取消 / 降级）与领域不变量

### 8.1 端口契约

| 端口 | 超时 | 重试 | 取消 / 资源回收 | 降级 |
|---|---|---|---|---|
| MCP stdio 子进程 (`McpStdioClient`) | 单次调用 `--call-timeout`（默认 `30s`） | 仅对含 `429` / `RESOURCE_EXHAUSTED` 的 JSON-RPC error 或 `isError: true` 按带抖动指数退避重试，最多重试 5 次（共 6 次尝试）；其余错误/超时/schema 错不重试 | 守护读写线程 + stderr 字节计数排空线程 + 有界队列 + `start_new_session=True` + 退出/超时对进程组 `SIGTERM`→`SIGKILL` | 同步失败退出非零（`--json` 时输出 `{"ok": false, "reason": "<code>"}`），保留旧快照逐字节不变且无临时文件残留，stderr 最多输出 1 行摘要 |
| `NotebookCatalogProvider.search_pointers` / `search` | 遵守 `RecallBudget.timeout_seconds`（由配置项 `timeout_s` 或默认每源超时传入） | 不自动重试（纯本地只读快照） | 宿主侧有界并发线程等待剩余墙钟截止时间，超时立即返回 | 快照缺失/损坏/`snapshot_dir` 无效报 `ProviderUnavailable(code="unavailable")`；超 `max_age_hours` 报 `ProviderUnavailable(code="index_stale")`；超 `stale_after_hours` 仍返回行并标 `stale: true`；`recall` 仅降级 `notebooks` 且不中断其他源 |

### 8.2 领域对象与不变量

- **值对象**：`NotebookCatalogConfig`、`SnapshotMeta`、`SourceRecord`、`NotebookRecord`（均为 `frozen=True, slots=True` dataclass，构造时完成校验）。
- **适配器工厂**：`factory(settings: Mapping[str, Any] | None = None) -> NotebookCatalogProvider` 仅做配置校验与对象组装，不在 `factory()` 内发起任何子进程或网络 IO；由 `SPEC = AdapterSpec(name="notebooks", kind="recall", factory=factory, ...)` 显式注册，来源名固定为 `"notebooks"` 不可改名。
- **核心不变量**：
  1. `link_template` 非 `None` 时必须恰含 1 个 `{id}` 占位符且不含其他花括号，否则 `factory` 启动即抛 `ValueError("bad_link_template")`（经核心改动 (b) 仅降级 `notebooks`）。
  2. `privacy` 仅接受精确匹配的 `"public"` / `"shared"` / `"local-private"`，其余一律归一化为 `"local-private"`；函数命名避开 `admit-everywhere` 25 个保留名。
  3. `snapshot_dir` 缺省、`null`、空串、纯空白或非字符串时 `factory` 不抛错（归一化为 `None`），召回时按不可用降级且不回显配置值。
  4. 任何返回指引行永不含正文字段（`snippet`、`body`、`text`、`content`、`full_text`、`excerpt`）。
  5. 任何同步 stdout/stderr 永不含笔记本标题、来源标题、中转命令行或令牌，且不写任何日志文件。
  6. `age_hours > max_age_hours` 恒报 `ProviderUnavailable(code="index_stale")`；`stale_after_hours < age_hours <= max_age_hours` 恒返回 `stale: True` 且不进 `degraded`。

---

## 9. 重大选型五问

1. **要解决什么问题？不改会怎样？**
   - 用户在外部 Notebook 中积累了大量专题资料，当前公开预览 API 仅暴露笔记本与来源标题（无正文与搜索接口）。不新增只读目录快照与召回适配器，agent 在 `recall` 时完全不知道用户在哪个笔记本里收集过某主题资料。
2. **有哪些可行方案？为什么选这个？**
   - 方案 A（选中）：独立外部适配器包 + 本地定时只读 MCP stdio 同步到 `0700/0600` 原子快照 + 本地只读词法召回 + 最小化通用核心改动 (a)/(b)。零新增第三方依赖、关闭态逐字节不变、不改 `admit()` 与核心存储、查询延迟 `< 1 ms`。
   - 方案 B（不选）：查询时实时调用 MCP stdio。会造成每次 `recall` 秒级延迟、受远端限流影响且违反本地检索离线可用原则。
   - 方案 C（不选）：把笔记本目录直接 `admit` 进 vault `memories/` 或引入 `mcp` SDK + `jieba`。前者污染 L0 权威记忆并破坏真相唯一性，后者引入未审批依赖且 `jieba` 冷启动延迟过高。
3. **请求和数据具体经过哪些步骤？状态存在哪里？**
   - 同步路径：`memfw-notebook-sync` → 校验目录 `0700` → **先拿非阻塞 `.sync.lock`**（冲突退出 `75`）→ 启动只读 MCP stdio 子进程 → `initialize` / `notifications/initialized` → 限速翻页 `list_notebooks(pageSize<=100)`（截断至 `--max-notebooks`）→ 逐本翻页 `list_sources(parent="notebooks/{id}", pageSize<=100)` → 全量 schema 校验 → 写 `0600` 临时文件并 `fsync` → 单次 `os.replace(tmp_meta, meta.json)` 提交 → 清理旧世代文件 → 必要时在 stderr 输出最多 1 行服务端 stderr 摘要。状态仅存于 vault 外部的 `<snapshot-dir>`（可删可重建）。
   - 召回路径：`vault.yaml` `runtime.recall.adapters` → `load_adapters_isolated` 逐项隔离加载 → `_compat_recall` / `Runtime.recall` 通过 `_start_pointer_adapter` 并行调用 `available()` 与 `search_pointers(...)` → 校验 `stat` 缓存并用共用测试时钟 `resolve_testing_now` 实时计算 `age_hours` → 匹配并按标题优先排序 → `_sanitize_pointer_row` 剥离非白名单字段并按 `okf.privacy` 走 clearance 过滤 → 合并进 `results`（不进 `withheld`），失败仅记入 `degraded` 与 `retrieval_health`。
4. **哪里可能失败？失败后怎么发现、恢复或停下来？**
   - 并发同步冲突 → 在启动服务端之前由 `.sync.lock` 拦截并退出 `75`（`EX_TEMPFAIL`），首个同步不受影响。
   - 中途 MCP error / `isError: true` / `schema_mismatch` / 超时 / 限速超 5 次重试 → 进程组回收、删除临时文件、旧快照逐字节保留；`--json` 时 stdout 输出 `{"ok": false, "reason": "<code>"}`，服务端 stderr 最多输出 1 行字节数与退出码摘要。
   - 快照缺失/损坏/`snapshot_dir` 无效/超 `max_age_hours` → `provider` 报 `unavailable` / `index_stale`，`recall` 在 `degraded` 与 `retrieval_health` 报告 `source_unavailable:notebooks`（太旧时 `degraded["notebooks"] = "unavailable:index_stale"`），其余来源照常返回。
   - 适配器加载失败（`bad_link_template` 或模块不可导入）→ 由核心改动 (b) 隔离降级（分别记为 `notebooks` 或 `adapter_<index>`），`memory` 与其余健康适配器照常返回，不回显配置值。
5. **用什么测试来验证？结果能证明什么？还有什么没验证？**
   - 单元测试与包装/架构/脱敏扫描测试覆盖配置校验与精确 3 值隐私边界、`snapshot_dir` 无效容错、共用测试时钟、MCP stdio 分页/双工具硬白名单/`isError: true`/先锁后启与并发退出 75/原子保留/`schema_mismatch` 与 `--json` 错误输出/限速 6 次尝试/上限截断/服务端 stderr 1 行摘要与零日志文件、Latin+CJK 匹配排序/新鲜度与降级码/深链接、核心改动 (a)/(b) 隔离与关闭态不变、回环假服务 `fake.py`。
   - 已验证：在合并 `release/0.8.1`（`ffa201ea`）后的完整树上，通过回环假 MCP stdio 服务与合成快照验证了全套协议、世代切换重试、并发、安全与核心隔离行为（含 `BoundedGatewayRunner`、`wiring.adapter_mode`、`wiring.timeout_for` 与保留/重名回退），以及 `ruff`、`mypy`、Py3.14 全量、Py3.11 导入/专项和 13 份关闭态金样逐字节比对。
   - 未验证：独立评测题集跑分（E1–E3）以及真实只读中转程序与远端 Notebook API 的本机上线检查（R2/R3）。

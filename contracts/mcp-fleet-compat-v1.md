# MCP Fleet 兼容层契约 v1 (`mcp-fleet-compat-v1`, 替换计划 S4)

状态：规范（Normative）。实现必须遵守本契约，不得反过来改契约去迁就代码。所有兼容行为由显式开关控制，**默认关闭**，在关闭态下保持既有 `memfw-mcp` 的 `initialize`、`tools/list`、`resources/*` 与全部既有工具路径**逐字节不变**。

> **安全与脱敏边界**：本契约及配套测试夹具**严禁**出现任何个人主目录、卷路径、真实主机名、真实 IP 地址或真实笔记标题；路径统一使用 `<vault-root>`、`<notes-root>`、`<bundle-ref>`、`<state-dir>`、`<cache-dir>` 等占位符，测试必须仅使用隔离临时目录与合成数据。

---

## §1 显式启用开关（默认关闭，逐字节兼容）

### 1.1 配置入口与默认值

兼容层开关 `fleet_compat` 及笔记本地源配置定义如下：

1. **环境变量**：`MEMFW_MCP_FLEET_COMPAT`
   - 去除首尾空白并转小写后：
     - `1 | true | yes | on` → `True`（启用兼容层）
     - `0 | false | no | off` → `False`（禁用兼容层）
     - 未设置或仅空白 → `None`（交由下级配置决定）
     - **任何其他值** → 必须立即抛出 `ValueError`（进程拒绝启动，与 `memfw.runtime.usage.env_switch` 保持一致，不得静默回退）。
2. **`vault.yaml` `mcp:` 分段**（复用既有 `mcp:` 分段，与 `mcp.attachments`、`mcp.local_originals` 并列）：
   - `mcp.fleet_compat`: `boolean`，默认 `false`。若值非布尔类型或 `vault.yaml` 不可读/解析失败，一律 fail-closed 为 `false`。
   - `mcp.notes_allow_local`: `boolean`，默认 `false`。门控 `notes_search` 与 `notes_explore` 的 `source="local"`（非布尔或不可读时 fail-closed 为 `false`）。
   - `mcp.notes_auto_source`: 可选字符串，枚举 `"memfw" | "qmd" | "local"`；用于覆盖 `source="auto"` 的默认目标。未设置或为空时，`source="auto"` 解析为 `"qmd"`；若配置为枚举之外的值，必须 fail-closed 拒绝（不得回退为静默扇出）。
   - `mcp.fleet_recall_labels`: `boolean`，默认 `false`（add-fleet-recall-labels，0.8.2）。为 `true` 时 `recall` 的 memory 行填充开放问题标签（见 §4 (9)）。缺省、`false` 或任何非布尔值（含字符串 `"true"`）一律按关闭处理，且**不**作为 `vault.yaml` 校验错误；每次请求读取当前代次。关闭时 `recall` 不读取开放问题，输出与未引入本键时逐字节相同。写了本键时，`memory_status` 的 `info` 附 `fleet_recall_labels:on` 或 `fleet_recall_labels:off`，值非布尔时另附 `fleet_recall_labels_not_boolean`；未写本键时 `memory_status` 不变。
3. **CLI 参数（`memfw-mcp`）**：
   - `--fleet-compat`（布尔开启标记）。未传该参数时传 `None` 给 `Gateway`（保留环境变量与 `vault.yaml` 的控制权）；传入 `--fleet-compat` 时显式传 `True`。
4. **`Gateway` 构造参数（`memfw.mcp.server.Gateway`）**：
   - `fleet_compat: bool | None = None`
   - `notes_gateway: Any = None`（可选注入笔记网关/适配器实例，供 `notes_search`、`notes_explore` 与 `recall` 复用；为 `None` 时按配置解析或按未配置处理）。

### 1.2 优先级与关闭态不变量

生效优先级严格按从高到低判定：

```text
explicit Gateway(..., fleet_compat=...) (非 None)
  > MEMFW_MCP_FLEET_COMPAT (非空合法值)
  > vault.yaml mcp.fleet_compat (合法布尔值)
  > False
```

**关闭态不变量（`fleet_compat=False`）**：
- `initialize`、`tools/list`、`resources/list`、`resources/read` 与全部 15 个既有基础工具（以及按原有开关启用的 `memory_used`、`attachment_search`、`attachment_get`）的 schema 与返回体必须与引入 S4 前**逐字节一致**。
- 仅在 Fleet 兼容模式存在的工具名（如 `recall`、`memory_explore`、`notes_search`、`notes_explore`、`memory_propose`、`conversation_list`、`conversation_search`、`conversation_get`、`conversation_handoff`、`candidates_stats`、`okf_propose`、`okf_status`）**绝不出现在 `tools/list`**，调用 `tools/call` 必须返回 JSON-RPC `-32601`（`unknown tool: <name>`）。

---

## §2 `tools/list` 共存清单（`fleet_compat=True`）

当 `fleet_compat=True` 时，统一后的 `memfw-mcp` 服务在同一 `tools/list` 中暴露 **27 个基础工具**（以及按既有开关追加的可选工具，最多 30 个），不破坏任何既有 `memfw` 调用方：

1. **16 个 `fleet-memory` 兼容工具**（与原接口同名）：
   - **4 个在既有入口上向后兼容增强的共有工具**：
     `memory_search`、`memory_get`、`memory_status`、`memory_remember`
   - **12 个兼容模式新增/并入的工具**：
     `memory_explore`、`memory_propose`、`notes_search`、`notes_explore`、`recall`、`conversation_list`、`conversation_search`、`conversation_get`、`conversation_handoff`、`candidates_stats`、`okf_propose`、`okf_status`
2. **11 个保留不变的既有 `memfw` 基础工具**：
   - `history_list`、`history_search`、`history_read`
   - `dream_run`、`dream_list`
   - `memory_related`、`memory_context`
   - `conversations_list`、`conversations_search`、`conversations_get`、`conversations_handoff`
3. **既有可选开关工具（按原开关独立门控）**：
   - `memory_used`（`runtime.usage.enabled` / `MEMFW_USAGE_SIGNAL`）
   - `attachment_search`、`attachment_get`（`mcp.attachments`）

> 兼容原则：共有工具与复数 `conversations_*` 工具必须保持既有 `memfw` 入参继续可用；新增参数均为可选或有安全默认值，`inputSchema` 保持扁平 `"type": "object"`（不在顶层使用 `oneOf`/`anyOf`），避免部分 MCP 客户端校验器拒收。

---

## §3 安全与隐私不变量（`fleet_compat=True`）

启用 `fleet_compat=True` 时，以下 5 条安全与隐私不变量强制生效，任何一条均不得降级或绕过：

### 3.1 默认 Clearance 收紧与 `"fleet"` 等级映射

- 当 `MEMFW_MCP_CLEARANCE` 与显式 `clearance` 均未设置或为空白时，兼容模式**严禁**进入不过滤态（`None`）：
  - 默认 `clearance` 必须收紧为 `REMOTE_CLEARANCE = frozenset({"public", "shared"})`。
  - 该收紧同时透传至记忆检索/读取与 `notes_gateway`（`notes_search` / `notes_explore`），确保未显式配置环境变量的兼容实例**绝不**裸放 `local-private` 文档或笔记。
- **`"fleet"` 词元同义映射**：
  - 在兼容模式 `clearance` 解析与写入侧 `privacy`（`memory_remember`）中，接受 `"fleet"`（不区分大小写）作为 `"shared"` 的同义词并归一化为 `"shared"`。
  - **绝不放宽 `local-private` 或 `unknown`**：`local-private` 仅在显式配置包含 `"local-private"` 时才放行；`unknown`（含未识别的 frontmatter `privacy`/`sensitivity`）在任何 clearance 下均 fail-closed 拒放。
  - 若 `clearance` 含任何除 `public | shared | fleet | local-private` 之外的非法词元，CLI 启动校验失败或运行时 fail-closed 收紧为 `MALFORMED_CLEARANCE = frozenset({"public"})`。
- 被拦截条目数量只能以汇总计数（如 `retrieval_health` 的 `withheld:<category>:<n>` 或 `output_meta.withheld`）报告，严禁在任何报错或元数据中回显被拒条目的路径或标题。

### 3.2 首轮 `initialize` 的 `caller_app` 锁定与禁用 `"operator"`

- 若服务端启动时未通过 `--app`、`MEMFW_APP` 或 `Gateway(..., app=...)` 显式配置 `app`（`self.app` 为空）：
  - 在**第一次**收到 JSON-RPC `initialize` 请求时，检查 `params.clientInfo.name`。
  - 仅当 `name` 为字符串且去除空白转小写后符合 `^[a-z0-9][a-z0-9_.-]{0,63}$` **且不为 `"operator"`** 时，将本次连接/网关实例的 `caller_app` 锁定为该规范化名称。
  - 若首轮 `clientInfo.name` 为 `"operator"`、格式非法或缺失，**绝不**提权为 `"operator"`（保持未绑定/拒绝绑定，涉及跨 app 策略时按无特权调用方 fail-closed 处理；若客户端显式以 `"operator"` 请求绑定可拒绝或保持空，无论如何 `caller_app` 绝不能成为 `"operator"`）。
- 在**后续任何** `initialize` 调用中，**完全忽略** `params.clientInfo`，已锁定的 `caller_app` 不可被中途篡改。
- 若服务端已在启动参数或环境变量中配置了 `app`，首轮及后续 `initialize` 的 `clientInfo.name` 均不得覆盖服务端配置；若启动参数或环境变量将 `app` 设为 `"operator"`（不区分大小写），必须直接拒绝启动（`ValueError`）。
- 任何工具入参（`app`、`agent`、`for_app`、`for_agent`、`as_app`）传入 `"operator"`（不区分大小写）时，一律 fail-closed 拒绝并置 MCP `isError: True`。

### 3.3 前导短横线、控制字符与路径遍历拦截

所有字符串标识符与路径参数（至少包括 `app`、`agent`、`session_id`、`for_app`、`for_agent`、`since`、`path`、`superseded_by`、`recall.query`、`memory_id`、`bundle`）必须执行前置安全校验，命中以下任一条件即拒绝：

- 以 `"-"` 开头（例如 `"-rf"`、`"--help"`，防止任何下游或跨进程参数注入）；
- 包含 NUL 字节 `\x00`；
- 包含 `..` 路径段（对标识符如 `session_id` 则禁止任意 `..` 子串）；
- 包含反斜杠 `\`、绝对根路径前导 `/`、`~` 或盘符前缀；
- 指向符号链接（路径各段及目标文件均须校验 `not is_symlink()` 并以 `O_NOFOLLOW` 只读打开，确认落在 `<vault-root>` / `<notes-root>` / 合法根目录边界内）。

### 3.4 `isError: True` 语义与错误信息脱敏

- 在 `fleet_compat=True` 下，只要 `tools/call` 处理器抛出异常，**或**返回字典中显式包含 `"ok": False`（例如参数校验失败的 `recall`、不支持源的 `notes_search`/`notes_explore`、失败的 `conversation_*`），MCP 协议层返回体**必须**设置 `"isError": True`。
- 所有返回给客户端的错误文本与 JSON 错误字段必须经过路径与隐私脱敏：
  - **绝对禁止**向客户端泄漏 `<vault-root>`、`<notes-root>` 物理根路径、`bundle_path`、`oldest_pending_id`、SQLite 内部查询/模式错误细节、或 Python 异常堆栈。
  - 真实文件路径与内部异常详情仅允许写入服务端 `stderr` 日志，客户端只接收固定安全错误码或经相对化/替换后的短消息。

### 3.5 无存在性探测（No Existence Oracle）

- `memory_get(path=...)`、`memory_get(memory_id=...)` 与 `memory_propose` 对以下所有失败场景**必须**返回**完全相同**的 `"not found"` 错误（且 `isError: True`），使调用方无法通过错误差异探测私密文件或损坏文件是否存在：
  1. 目标文件或 `memory_id` 不存在；
  2. 目标路径无效或无法在安全边界内解析（含受限集合/非记忆路径）；
  3. 目标或沿途目录为符号链接；
  4. 实时文件头校验失败：frontmatter 超过 `200` 行、缺少闭合 `---`、或使用 `{ ... }` YAML flow-map 语法；
  5. 因 `privacy` / `clearance` / `tenant` / `source` / `retired` 策略被拦截而不可见。

---

## §4 16 个兼容工具逐一契约规范

### 4.1 16 工具总览表

| # | 工具名 | 既有/新增 | 核心入参（Fleet 兼容） | 顶层 `retrieval_health` | 关键不变量 / 特殊输出 |
|---:|---|---|---|---|---|
| 1 | `memory_search` | 共有增强 | `query*`, `max_tokens=2000`, `include_retired=False`, `status`, `fresh_only=False` + `memfw` 参数 | **总是存在** | 预算裁剪、`okf` 块、`output_meta`、默认收紧 clearance |
| 2 | `memory_explore` | 新增 | `query*`, `max_tokens=2000`, `top=2`, `max_lines=120` | **总是存在** | 单步取正文、禁用 shadow、单篇失败保留 `result`+`read_error` 并加 `source_error:memory_get` |
| 3 | `memory_get` | 共有增强 | `path` 或 `memory_id`, `max_lines=200` | 无 | 无存在性探测；`path` 查返 `{path, requested_path, content, [meta_index], [okf]}` |
| 4 | `memory_status` | 共有增强 | `{}` | 无 | 保留 `memfw` 计数，新增 `candidates`、`recall_adapters`、`state`、`issues`、`info`；零路径/ID 泄漏 |
| 5 | `memory_remember` | 共有增强 | `content*`, `title="agent-memory"`, `tags`, `related`, `privacy` | 无 | `authority: False`；`"fleet"` 映射为 `"shared"`；私密文本不出本机 |
| 6 | `memory_propose` | 新增 | `path*`, `lifecycle*`, `reason=""` (`<=200`), `superseded_by=""` | 无 | `{proposal, requires_human_approval: True, authority: False}`；无存在性探测 |
| 7 | `notes_search` | 并入兼容 | `query*`, `limit=5` (`1..20`), `source="auto"`, `min_query_coverage` + 过滤参 | 成功及未配 `qmd` 时存在 | 单源路由；`local` 需开关；`groove` 与未配 `qmd` 返 `not_supported` |
| 8 | `notes_explore` | 新增 | `query*`, `limit=3` (`1..20`), `source="auto"` | 成功及未配 `qmd` 时存在 | 含 `headings/sections/links/content_chars/[graph]`；单篇失败直接挂 `read_error`（无 `result` 包装）+ `source_error:notes_get` |
| 9 | `recall` | 新增 | `query*` (单行 `<=500`), `intent="any"`, `since`, `limit=10` (`1..50`) | **仅 `ok: True` 时存在** | 参数错返 `{ok: False, error}` **无** `retrieval_health`；`by_source`；单源回退记 `degraded` 非 `fallback` |
| 10 | `conversation_list` | 单数别名 | `app`, `agent`, `since`, `limit=20`, `offset=0` | 无 | 锁死 `caller_app`（`as_app`），禁 `"operator"` |
| 11 | `conversation_search` | 单数别名 | `query*`, `app`, `agent`, `since`, `limit=10`, `offset=0`, `mode`, 标签/归档/窗口参 | **总是存在** | 复用 `SharePolicy` + 二次脱敏；`ok: False` 置 `isError: True` |
| 12 | `conversation_get` | 单数别名 | `session_id*`, `app`, `start=0`, `end`, `max_bytes=16384` | 无 | 锁死 `caller_app`，严格 ID 校验 |
| 13 | `conversation_handoff` | 单数别名 | `session_id*`, `app`, `for_app`, `for_agent`, `max_bytes=16384` | 无 | 同时兼容 `for_app` 与 `for_agent`；两者冲突则报错 |
| 14 | `candidates_stats` | 新增 | `{}` | 无 | `{pending_total, by_dir, oldest_pending_days, approved, rejected}`；不读正文、零路径/`oldest_pending_id` |
| 15 | `okf_propose` | 新增 | `bundle*`, `reason*` | 无 | 剥离 `bundle_path`，仅返 `bundle_ref`/`bundle_sha256`、`authority: False`、`requires_human_approval: True` |
| 16 | `okf_status` | 新增 | `{}` | 无 | `{pending, approved, rejected, deployed}`；坏文件/符号链接安全跳过；剥离路径 |

> 注：表中带 `*` 为必填参数。`retrieval_health` 必须符合 `schema == "retrieval-health/1"` 且仅使用 `memfw.retrieval.health.REASON_CODES` 已注册原因码，健康模块不得修改任何结果的排序或分数。

---

### 4.2 逐工具详细定义

#### (1) `memory_search`
- **入参**：
  - Fleet 兼容参：`query`（string，必填）、`max_tokens`（integer，默认 `2000`，正整数预算）、`include_retired`（boolean，默认 `false`）、`status`（string，可选）、`fresh_only`（boolean，默认 `false`）。
  - 既有 `memfw` 参（全数保留兼容）：`limit`（integer，默认 `10`）、`mode`（`fts | hybrid | vector | multihop | two_stage`，默认 `"hybrid"`）、`policy`（`compat_fts | strict`，默认 `"compat_fts"`）、`rounds`、`source`、`scope`、`search_scope`（`memories | events | all`）、`include_change_events`（boolean，默认 `false`）、`intent`、`labels`（boolean，默认 `false`）、`include_history`（boolean，默认 `false`）、`as_of`。
- **行为规则**：
  - **默认隐私与生命周期收紧**：受 §3.1 紧缩 clearance 约束；当 `include_retired=False` 时，必须在返回及预算统计前剔除全部 `retired` 记忆；若依赖的 `meta-index` / 生命周期状态不可校验且 `include_retired=False`，必须 fail-closed 返回空结果并标记降级。
  - **过滤与预算**：按 `status` 精确过滤、`fresh_only=True` 过滤已过期/标记陈旧条目，随后按 `max_tokens` 对命中行执行截断控制。
- **返回结构**：
  - 保留原有 `results`（及按 `searchable-memory-v1` 条件附带的 `events`）等既有字段。
  - 兼容命中行附带 `okf` 元数据块（含 `type`、`status`、`trust`、`lifecycle`、`privacy`、`stale_after`、`sources_count`、`concept_id`）。
  - 顶层附带 `output_meta`（如被扣留统计整数、token 裁剪信息、只计数不含路径的读错计数）与 `retrieval_health`（`schema == "retrieval-health/1"`；按需触发 `withheld:privacy:<n>`、`withheld:retired:<n>`、`withheld:other:<n>`、`meta_index_stale`、`qmd_live_read_errors:<n>`、`adapters_shadow`）。

#### (2) `memory_explore`
- **入参**：
  - `query`（string，必填）
  - `max_tokens`（integer，默认 `2000`，正整数）
  - `top`（integer，默认 `2`，`1..10`）
  - `max_lines`（integer，默认 `120`，正整数，上限受控）
- **行为规则**：
  - 单步完成「检索 + 前 `top` 篇严格复检读正文」，全程**禁用后台 shadow 运行**（`shadow_allowed=False`）。
  - 对每条候选正文执行与 `memory_get` 等价的安全路径校验、clearance 复核与实时 200 行 frontmatter 检查，并按 `max_lines` 与总 `max_tokens` 预算裁剪。
  - 单篇读取失败（文件缺失、权限/隐私拦截、符号链接、frontmatter 违规、超时或传输异常）**不得中止其余篇目或静默吞错**：必须在该条目保留原始 `"result"` 并附加 `"read_error": "<sanitized error>"`。
  - 当检索本身非空（`search` 阶段的 `retrieval_health["mode"] != "empty"`）且至少一项存在 `"read_error"` 时，必须在顶层 `retrieval_health["reasons"]` 中追加 `"source_error:memory_get"` 并重新推导 `mode`/`confidence`。
- **返回结构**：
  - `{"query": str, "mode": str, "search": dict, "items": list, "retrieval_health": dict}`（无路径可供读取的命中可计入可选 `"skipped_without_path"`）。
  - `items` 元素格式为二选一：
    - 成功：`{"result": <hit>, "path": "<rel-path>", "content": "<bounded text>"}`（有 OKF 元数据时附 `"okf": {...}`）
    - 失败：`{"result": <hit>, "read_error": "<sanitized error>"}`

#### (3) `memory_get`
- **入参**：
  - `memory_id`（string，可选）
  - `path`（string，可选，相对路径或受支持的合法旧映射路径）
  - `max_lines`（integer，默认 `200`，正整数）
  - 运行时校验：`memory_id` 与 `path` 至少须提供一项；若同时提供但指向不一致或任一非法，fail-closed 拒绝（`isError: True`）。
- **行为与返回**：
  - 仅按 `memory_id` 调用时：保持既有 `memfw` 返回格式（`id, title, body, layer, tier, type, source, provenance, tags, epistemic, causal, causal_record, limitations, experience`），经 §3.1 clearance 复检。
  - 按 `path` 调用时：执行 §3.3 路径安全检查（禁止前导 `-`、`\x00`、`..`、`\`、前导 `/`、符号链接）、clearance 检查与实时前 `200` 行 YAML frontmatter 检查（拒绝未闭合 `---` 或 `{` flow-map），按 `max_lines` 截断正文，返回：
    `{"path": "<resolved-rel-path>", "requested_path": "<raw-path>", "content": "<text>", ...}`（可选附 `meta_index`、`okf`、`truncated`）。
  - **无存在性探测**：严格执行 §3.5（缺失、非法目标、符号链接、超 200 行/未闭合/flow-map frontmatter、隐私拒放一律返回完全相同的 `"not found"` 报错与 `isError: True`）。

#### (4) `memory_status`
- **入参**：`{}`
- **返回结构**：
  - 保留既有 `memfw` 顶层字段：`memories`、`memory_documents`、`change_event_documents`、`vault_documents_considered`、`layers`、`tiers`、`index_exists`、`log: {"event_count": int, "head": str}`。
  - 新增 Fleet 诊断字段：
    - `candidates`: 与 `candidates_stats` 同源且同口径的脱敏统计对象（不含 `oldest_pending_id` 与路径）
    - `recall_adapters`: 已配置召回适配器与状态摘要（不含端点密钥或本机绝对路径）
    - `state`: `"ok" | "degraded"`
    - `issues`: 固定短码列表（如 `"no_embedder"`、`"candidates_backlog:<n>:<days>d"`、`"index_stale:<name>:<hours>h"`），严禁包含原始路径、`drift_paths` 或异常堆栈
    - `info`: 固定信息码列表（如 `"adapters_mode:<mode>"`、`"decay_all_retain"`）
  - **严格脱敏**：响应中绝不允许出现 `oldest_pending_id`、任何绝对文件系统路径或原始异常文本。

#### (5) `memory_remember`
- **入参**：
  - `content`（string，必填，非空且 UTF-8 字节数 `<= 65536`）
  - `title`（string，可选；**在 `fleet_compat=True` 下默认 `"agent-memory"`**，`fleet_compat=False` 下维持原默认 `"memory"`）
  - `tags`（array of string，可选）
  - `related`（array of string，可选）
  - `privacy`（string，可选：`public | shared | local-private | fleet`；兼容模式将 `"fleet"` 归一化为 `"shared"`，其余非法值拒绝并置 `isError: True`）
- **行为与返回**：
  - 严格非权威暂存（`authority: False`）：仅写入 `_candidates/remember/` 候选目录，绝不修改权威 vault；遵循已启用的 write-gate 检查（秘密规则/配额/注入检查）及 `local-private` 不离机本地建议保护。
  - 返回 `{"staged_candidate": "_candidates/remember/...", "authority": False, "suggestions": [...]}`（路径仅为相对 POSIX 路径，不含 `<vault-root>` 绝对前缀）。

#### (6) `memory_propose`
- **入参**：
  - `path`（string，必填，相对记忆路径）
  - `lifecycle`（string，必填，枚举 `"active" | "superseded" | "retired"`）
  - `reason`（string，可选，默认 `""`，最大长度 `200` 字符；超过 `200` 字符必须拒绝）
  - `superseded_by`（string，可选，默认 `""`，替代记忆相对路径；非空时执行 §3.3 路径安全与可见性校验，禁止自指 `superseded_by == path`；当 `lifecycle == "superseded"` 时可要求或校验有效替代目标）
- **行为与返回**：
  - 目标 `path`（及非空 `superseded_by`）执行与 `memory_get(path=...)` 同等严格的边界、符号链接、clearance 与 200 行 frontmatter 校验，并遵守 **§3.5 无存在性探测规则**。
  - 操作者身份仅从服务端 `SourceContext` / 锁定 `caller_app` 推导，绝不信任入参自报身份。
  - 只将生命周期变更提案写入待人工审阅队列，**绝不**直接改写记忆文件或权威状态。
  - 返回：`{"proposal": {...}, "requires_human_approval": True, "authority": False}`。

#### (7) `notes_search`
- **入参**：
  - `query`（string，必填）
  - `limit`（integer，默认 `5`，运行时严格校验 `1 <= limit <= 20`，非整数、布尔或越界直接拒绝并置 `isError: True`）
  - `source`（string，默认 `"auto"`，允许值 `"auto" | "qmd" | "memfw" | "local" | "groove"`）
  - `min_query_coverage`（number，可选，`0.0 <= v <= 1.0`；必须实际透传至 `RetrievalConfig` 触发拒答判定）
  - 兼容保留 `memfw-notes` 可选过滤参数（供 `"memfw"` 源使用）：`mode`、`path_prefix`、`tags`、`course`、`tenant`、`candidates`、`rrf_k`、`task_id`、`rerank_candidates`、`rerank_model`、`metadata`、`since`、`until`。
- **单源路由与错误信封**：
  - **禁止静默扇出**：每次调用只路由到单一目标源。
  - `source="auto"`：读取 `vault.yaml` `mcp.notes_auto_source`（若未设则默认 `"qmd"`）。
  - `source="local"`（含 `auto` 解析为 `local`）：仅当 `vault.yaml` `mcp.notes_allow_local: true` 时允许执行；否则 fail-closed 返回 `{"ok": False, "error": "..."}` 且置 `isError: True`。
  - `source="groove"`：直接显式拒绝，返回：
    `{"ok": False, "reason_code": "not_supported", "error": "<sanitized reason>"}` 且置 MCP `isError: True`。
  - `source="qmd"` 且服务端未配置可用的 QMD 笔记源/适配器时：显式返回：
    `{"ok": False, "reason_code": "not_supported", "error": "<sanitized reason>", "retrieval_health": <retrieval-health/1>}` 且置 MCP `isError: True`。
  - 其他未知 `source`：fail-closed 返回 `{"ok": False, "error": "..."}` 且置 `isError: True`。
- **返回结构（成功）**：
  - `{"query": str, "ok": True, "sources": [str], "results": [{"source": str, "path": str, "title": str, "score": float, "snippet": str, ...}], "errors": list, "source_count": int, "retrieval_health": dict}`（命中结果经安全相对路径校验与 §3.1 clearance 过滤；当后端为 `memfw` `NotesRetriever` 时同时保留 `abstained`、`abstain_reason`、`trace_id` 等字段）。

#### (8) `notes_explore`
- **入参**：
  - `query`（string，必填）
  - `limit`（integer，默认 `3`，运行时严格校验 `1 <= limit <= 20`）
  - `source`（string，默认 `"auto"`，路由、`mcp.notes_auto_source`、`mcp.notes_allow_local`、`groove` 及未配置 `qmd` 的 `not_supported` 规则与 `notes_search` 完全一致）
- **行为规则**：
  - 先按选定源检索前 `limit` 篇笔记，再对每篇命中执行安全相对路径解析（含 `NotePathMap` 确定性映射）、`O_NOFOLLOW`、`notes_root` 越界防护、单篇读取大小上限（`300 KiB`）及实时 privacy clearance 复检，解析 Markdown 标题树与段落结构。
  - **单篇失败返回约定（无 `"result"` 包装）**：若单篇原文读取或解析失败（超限、越界、符号链接、隐私拦截、映射歧义或传输异常），不得中止其他条目或静默吞错，必须在**该结果项自身**直接写入 `"read_error": "<sanitized error>"`（**不包一层 `"result"` 键**），并在顶层 `retrieval_health["reasons"]` 发射 `"source_error:notes_get"`。
- **返回结构（成功）**：
  - `{"query": str, "ok": True, "search": dict, "results": list, "errors": list, "retrieval_health": dict}`
  - 正常结果项包含检索字段及 `headings`、`sections`、`links`、`content_chars`（可选 `graph` 邻接/目录层级元数据）；读取失败项为原检索摘要项直接附 `"read_error"`。

#### (9) `recall`
- **入参**：
  - `query`（string，必填；单行非空字符串，长度 `<= 500`，严禁包含 `\r`/`\n`/`\x00`，严禁以 `"-"` 开头）
  - `intent`（string，默认 `"any"`，允许值 `"fact" | "decision" | "progress" | "knowledge" | "any"`）
  - `since`（string，可选，ISO-8601 时间边界；禁前导 `"-"` 与 `\x00`）
  - `limit`（integer，默认 `10`，运行时校验 `1 <= limit <= 50`）
- **参数错误规则**：
  - 任意参数校验失败时，必须返回 `{"ok": False, "error": "<sanitized reason>"}`，**刻意不携带 `retrieval_health` 键**，且 MCP 协议层置 `isError: True`。
- **行为规则**：
  - 基于 `memfw.recall.kernel.RecallKernel` 编排记忆、已配置笔记/QMD/适配器与会话多源召回，全程执行 §3.1 紧缩 clearance 与 §3.2 `caller_app` 约束。
  - 支持 ontology 查询扩展、按 `intent` 分配 RRF 权重、`own_session_excluded`（排除调用方当前自身活跃会话命中，避免自回音）、以及同概念更新记忆存在时为旧记忆标注 `possibly_stale: True`、`newer_ref`、`stale_concept`。
  - **单源降级不标全次 fallback**：多源召回下某个子源回退（`source_fallback:<name>` / `fts_fallback`）只能使本次 `retrieval_health["mode"]` 变为 `"degraded"`，**绝不能**将多源 `recall` 整次标为 `"fallback"`。
  - `retrieval_health` 必须包含按 `source-split-report-v1` 规范生成的 `by_source`（`memory`、`notes`、`conversations` 三大类独立计数与状态）。
  - **memory 行开放问题标签**（仅当 §1.1 `mcp.fleet_recall_labels` 为 `true`）：每条 `source == "memory"` 的结果行保留原有 `recall_labels`，在其后追加与原生 `memory_search labels=true` 同一规则的开放问题标签——对每个与该行 `about` 共享概念的可见开放问题加 `open_question:<id>`（按 id 升序，问题不标自己），若有可见开放问题的 `conflicts` 列出该行再加 `conflicted`。「可见」指问题未解决（无 `resolved_by`、无 `valid_to`、未被取代），且在不带 `since` 时有资格作为 Fleet `recall` 的一行返回（租户、`allowed_sources`、§3.1 clearance 含 meta-index 隐私、生命周期、非归档）；不可见问题的 id 不得出现在响应任何位置。标签在融合与截断之后计算，不改变 `results` 的成员、顺序与 `score`；notes、conversations 行与 `events` 不变。标签计算上限 1.5 秒（配置了 memory 来源时限时取较早者；`runtime.recall.source_timeouts.memory_labels` 来源时限若更早则以其为截止），调用方等待与 worker 使用同一截止。worker 在读每个文件之前、以及每次完整解析之后检查截止，到点停止；调用方等待到点后还有下述 0.1 秒宽限。问题文件读不了且有未完成的写事务（pending transaction）时报 `source_error:memory_labels`（按失败类型判定，不在读失败之后补查写事务），读不了但没有写事务、或解析失败的文件静默跳过（与原生 `labels=true` 相同）；出错、超时或名额满时保留原行，并以来源名 `memory_labels` 记入 `sources`、`degraded`（`source_error:memory_labels` / `source_timeout:memory_labels` / `source_busy:memory_labels`）与 `retrieval_health`。
    - **Fleet 比原生 `memory_search labels=true` 更严的情形**（这类问题在 Fleet 不产生标签，原生照常）：frontmatter 含 YAML 锚点或别名；flow-map 形式的 frontmatter（`{...}`）；读字节之前以 `lstat`（不跟随符号链接）判定为既非普通文件也非符号链接（例如 FIFO；目录在原生侧读取时同样被跳过、不产生标签，不算更严）、或大于 2 MiB（2,097,152 字节）的问题文件，直接跳过且不记 `degraded`（原生不做这两项检查；符号链接形式的问题文件两边都跳过，不算更严）；归档（cold 或 stub）的问题；Fleet 行准入按 `sensitivity` 扣留的问题；以及上文的写事务情形（Fleet 整次标签查找报 `source_error:memory_labels`，原生只跳过该文件）。含 `%TAG` 指令的问题文件不会被字节预筛跳过，交给与原生相同的完整解析决定，两边结果一致。
    - **worker 宽限（0.1 秒）**：只对 `memory_labels` 与 `memory_metadata`（后者仅在下述截止开关开启时）两个来源生效，其他来源不加宽限。调用方等待到点后，再等最多 0.1 秒（且不超过整次 `recall` 截止之后 0.1 秒），让 worker 退出并归还工作名额；宽限内才完成的结果与异常一律丢弃，仍报 `source_timeout:<source>`。因此一般情况下紧接着的请求不会因这两个 worker 报 `source_busy:memory`。已知限制：单个问题文件（不超过 2 MiB）一次完整解析就超过 0.1 秒时（例如 frontmatter 很大，或机器负载很高），worker 仍占着名额，在默认 `max_inflight: 1` 下紧接着的请求仍可能报 `source_busy:memory`，整个 memory 来源 0 行。
    - **`memory_metadata` 截止（修复例外，默认开）**：`memory_metadata` worker（扫描同概念的较新记忆，用于 `possibly_stale` 标注）在读每个条目之前检查与调用方相同的截止（memory 来源截止与 `runtime.recall.source_timeouts.memory_metadata` 中较早者），到点停止并记为 `source_timeout:memory_metadata`（不是 `source_error`）。开关 `runtime.recall.memory_metadata_deadline`：只有 YAML 布尔 `false` 关闭（按 YAML 1.1，裸写的 `no`、`off` 也是布尔 `false`）；缺省、`true`、带引号的 `"false"`、`0`、`null` 及其他非布尔值都按开处理，不报 `config_error`，也不出现在 `memory_status`。每次请求从当次 `vault.yaml` 快照读取，改后不必重启。写 `false` 时同时关闭该 worker 的截止检查与 0.1 秒宽限，`memory_metadata` 回到 v0.8.2 的行为（回滚用）；再加上 `mcp.fleet_recall_labels` 关闭，本节的标签、截止与宽限行为全部退出（0.8.3 其他变化由各自的开关回滚，例如 `privacy.missing_default_unified`）。
- **返回结构（成功）**：
  - `{"ok": True, "query": str, "intent": str, "since": str | None, "limit": int, "notice": str, "ontology": dict, "sources": list, "degraded": dict | list, "results": list, "output_meta": dict, "elapsed_ms": int, "retrieval_health": dict}`（当 `intent == "progress"` 时按 `searchable-memory-v1` 可附带独立 `events` 列表，最多 5 条，绝不混排进 `results`）。
  - `output_meta` 包含 `own_session_excluded` 及脱敏扣留计数。

#### (10) `conversation_list`
- **入参**：`app`（string，可选）、`agent`（string，可选，`app` 的兼容别名；与 `app` 同时提供且规范化后不一致时拒绝并置 `isError: True`）、`since`（string，可选）、`limit`（integer，默认 `20`，`1..50`）、`offset`（integer，默认 `0`，`>= 0`）。
- **安全与行为**：受 §3.2 `caller_app` 锁与禁 `"operator"` 约束，复用 `ConversationShare.list_sessions` 与 `SharePolicy`。
- **返回**：`{"notice": str, "as_app": str, "sessions": list, "next_offset": int | None}`；错误返回 `{"ok": False, "error": ...}` 并置 `isError: True`。

#### (11) `conversation_search`
- **入参**：与 `conversations_search` 完全一致：`query`（string，必填）、`app`、`agent`（与 `app` 冲突时拒绝）、`since`、`limit=10`（`1..50`）、`offset=0`、`mode`（`default | two_stage`）、`task_type`、`outcome`、`project`、`component`、`intent_like`、`archived_only`、`with_archive_state`、`with_session_card`（boolean，默认 `false`）、`windows=2`、`window_turns=1`、`max_bytes=16384`。
- **`with_session_card`**：语义同 Python `ConversationShare.search(with_session_card=True)` 与 CLI `--with-session-card`。不传、`false` 或 `null` 时默认模式每项仍只有 `ref/app/session_id/offset/role/ts/snippet` 七字段（另加 `with_archive_state` 的 `archived`），输出与不传逐字节相同；`true` 时每项加 `session_card`，其 `suggested_start` 等于该项 `offset`；`mode=two_stage` 本身总带卡片，此开关不改变其形状；非布尔值按 `with_archive_state` 同样的方式拒绝（`with_session_card must be a boolean`，`isError: True`）。常规 handler 与 Fleet 兼容 handler 行为一致。
- **安全与行为**：受 §3.2 `caller_app` 锁、禁 `"operator"` 及 §3.3 校验约束；输出经二次脱敏。
- **返回**：与 `conversations_search` 一致（`notice`、`as_app`、`results`/`sessions`、`next_offset`、`retrieval_health`）；错误或 `ok: False` 时置 `isError: True`。

#### (12) `conversation_get`
- **入参**：`session_id`（string，必填，严格校验无前导 `-`、无 `/`、`\`、`..`、`\x00`）、`app`（string，可选，禁 `"operator"`）、`start`（integer，默认 `0`）、`end`（integer，可选）、`max_bytes`（integer，默认 `16384`）。
- **返回**：`{"notice": str, "as_app": str, "session": dict, "turns": [{"index": int, "ref": str, "role": str, "ts": str, "text": str, "withheld": bool, "tool_calls": list}], "truncated": bool, "next_start": int | None}`；错误或 `ok: False` 时置 `isError: True`。

#### (13) `conversation_handoff`
- **入参**：
  - `session_id`（string，必填，严格 ID 校验）
  - `app`（string，可选，禁 `"operator"`）
  - `for_app`（string，可选，Fleet 参数名）
  - `for_agent`（string，可选，`memfw` 参数名）
  - **冲突拒绝规则**：`for_app` 与 `for_agent` 均须符合合法 app 命名且禁 `"operator"`、禁前导 `-`；若**两者同时传入且规范化值不同**，必须显式报错拒绝（`isError: True`）。
  - `max_bytes`（integer，默认 `16384`）
- **返回**：`{"notice": str, "as_app": str, "kind": "handoff", "for_agent": str | None, "source": dict, "system": dict, "truncated": bool, "schema": str, "redaction_policy": str, "omitted_fields": list}`（可选 `model_summarized`、`for_app` 兼容键）。错误或 `ok: False` 时置 `isError: True`。

#### (14) `candidates_stats`
- **入参**：`{}`
- **行为规则**：
  - 基于待审候选目录（如 `memfw.meta.staging.list_reviewable_candidates` 与审批账本统计）汇总状态计数与积压天数，**仅扫描相对文件名与文件 `mtime`**（忽略符号链接）。
  - **严禁读取任何候选文件内容**；严禁输出 `oldest_pending_id`、具体文件名或本机绝对路径。
- **返回结构**：
  - 严格字段白名单：`{"pending_total": int, "by_dir": dict[str, int], "oldest_pending_days": int | float | None, "approved": int, "rejected": int}`。

#### (15) `okf_propose`
- **入参**：
  - `bundle`（string，必填，相对 bundle 引用标识；拒绝前导 `-`、`\x00`、`..`、`\`、绝对路径及符号链接）
  - `reason`（string，必填，非空）
- **行为与返回**：
  - 仅在本地队列创建待审 OKF 部署提案（`status: "pending"`、`authority: False`、`requires_human_approval: True`）；审批与部署严格限制仅限人类 TTY `SourceContext`，MCP 绝不直接修改权威本体或部署 bundle。
  - **必须剥离本机 `bundle_path` 绝对路径**，仅返回安全相对标识 `bundle_ref` 与 `bundle_sha256`。
  - 返回：`{"approval_id": str, "status": "pending", "bundle_ref": str, "bundle_sha256": str, "concept_count": int, "generated_at": str, "reason": str, "created_at": str, "created_by": str, "requires_human_approval": True, "authority": False}`。

#### (16) `okf_status`
- **入参**：`{}`
- **行为与返回**：
  - 只读汇总本地 OKF 提案状态队列中的元数据摘要；遇到符号链接、非普通文件、损坏或非 UTF-8 的 `proposal.json` 必须**安全跳过**（不得崩溃，不得回显本机路径）。
  - 从每条记录中剥离 `bundle_path` 等任何文件系统绝对路径，仅保留安全标识（`bundle_ref`）、`bundle_sha256`、`approval_id`、`status`、`concept_count`、`reason`、`created_at` 等脱敏摘要。
  - 返回：`{"pending": list, "approved": list, "rejected": list, "deployed": list}`。

---

## §5 验收测试矩阵（黑盒合成夹具）

所有自动化验收测试必须仅使用内存夹具或临时合成目录（零真实主机、零真实库、零个人路径）：

| 编号 | 验证项 | 关键断言 |
|---|---|---|
| **T1** | 默认关闭与优先级 | 未设开关/`MEMFW_MCP_FLEET_COMPAT=0`/`vault.yaml` `fleet_compat: false` 时，`tools/list`、`initialize` 与 15 个旧工具逐字节不变；调 Fleet 独占工具返回 `-32601`；非法环境变量值启动报错 `ValueError`；`explicit > env > vault.yaml > False` 生效 |
| **T2** | 27 工具共存 | `fleet_compat=True` 下 `tools/list` 含全部 16 个 Fleet 工具 + 11 个既有基础工具（共 27 个，含 opt-in 开关工具不冲突），所有既有工具调用保持向后兼容 |
| **T3** | 默认收紧与 `"fleet"` | 未设 `MEMFW_MCP_CLEARANCE` 时默认仅为 `public,shared`；`local-private` 记忆与笔记全部拦截并计入 `withheld:privacy:<n>`；`"fleet"` 正确解析为 `"shared"`；`unknown` 永远不放行 |
| **T4** | `caller_app` 锁与禁 `"operator"` | 未设 `--app`/`MEMFW_APP` 时首轮 `initialize` `clientInfo.name` 锁定 `caller_app`；次轮 `initialize` `clientInfo` 被忽略；启动参数或工具入参传 `"operator"` 一律拒收并置 `isError: True` |
| **T5** | 注入、遍历与无存在性探测 | 前导 `-`、`\x00`、`..`、`\`、符号链接全拒；`memory_get(path=...)` 与 `memory_propose` 对缺失/非法/符号链接/>200 行/未闭合/flow-map/隐私拦截返回完全相同的 `not found` |
| **T6** | `isError: True` 与脱敏 | 所有 `{"ok": False, ...}` 与异常均设 `isError: True`；所有返回及报错不含 `<vault-root>`、`<notes-root>`、`bundle_path`、`oldest_pending_id` 或堆栈 |
| **T7** | `retrieval_health` 与单/多源语义 | `memory_search`、`memory_explore`、`notes_search`、`notes_explore`、`recall`（`ok: True`）、`conversation_search` 均含合法 `retrieval-health/1`；`recall` 参数错无 `retrieval_health`；`memory_explore` 部分失败带 `result`+`read_error`+`source_error:memory_get`；`notes_explore` 部分失败直接带 `read_error`（无 `result` 包装）+`source_error:notes_get`；`recall` 单源退回呈 `degraded` 非 `fallback` |
| **T8** | `notes_*` 路由与 `not_supported` | `local` 受 `mcp.notes_allow_local` 门控；`auto` 依 `mcp.notes_auto_source`；`groove` 与未配置 `qmd` 明确返回 `not_supported` + `isError: True`；`min_query_coverage` 触发拒答 |
| **T9** | 写暂存与非权威队列 | `memory_remember`（兼容默认标题 `"agent-memory"`）、`memory_propose`、`okf_propose` 全返回 `authority: False`；`candidates_stats` 与 `okf_status` 零路径与正文泄漏 |

---

## §6 已知差异与设计说明（Known Differences / Design Notes）

1. **为什么 `notes_search` / `notes_explore` 的 `source="groove"` 返回显式 `not_supported`**：
   - `fleet-memory` 旧环境曾支持外部 `groove` 笔记后端，但该来源属于历史外部系统，**不属于 `memfw` 内核能力**且在替换架构中已退出支持。
   - 若对 `source="groove"` 静默回退到 `memfw` 或 `qmd`，会掩盖调用方显式指定的来源意图并制造假空/错源答案；若抛通用内部错则不利于调用方降级处理。因此本契约强制显式返回 `{"ok": False, "reason_code": "not_supported", "error": ...}` 并置 `isError: True`。

2. **为什么未配置 QMD 源时 `source="qmd"` 返回显式 `not_supported`（且附 `retrieval_health`）**：
   - `memfw-mcp` 默认是本地纯 vault 服务，并非所有部署或测试环境都接入了 QMD 笔记源（`notes_gateway` QMD 通道或远程适配器）。
   - 当调用方显式指定 `source="qmd"`（或 `source="auto"` 解析到 `"qmd"`）而服务端尚未配置可用 QMD 笔记源时，不能伪装成健康无命中（`no_match`）或静默改查本地 SQLite。返回 `{"ok": False, "reason_code": "not_supported", "error": ..., "retrieval_health": ...}` 配合 `isError: True`，既明确告知该能力未配置，又保留结构化健康诊断供上游汇总与判断。

3. **`NotesGateway` 的 `min_query_coverage` 透传缺陷修复说明**：
   - 在现有 `src/memfw/notes/mcp.py` 中，`NotesGateway.call("notes_search", args)` 构造 `RetrievalConfig(...)` 时遗漏了 `min_query_coverage` 参数（导致 `retriever.config.min_query_coverage` 恒为 `None`），随后 `_cleared_hits(...)` 读取的仍是该恒为 `None` 的字段，造成客户端传入的 `min_query_coverage` 阈值在 MCP 层实际失效。
   - 实现 S4 时，必须在 `NotesGateway`（及兼容层 `notes_search` 入口）中显式校验并将 `args.get("min_query_coverage")` 透传写入 `RetrievalConfig(min_query_coverage=...)`，同时确保未传或显式 `None` 时维持原有不触发阈值拒答的默认行为。

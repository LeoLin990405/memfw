# Conversations v3 契约：统一入库、查询、交接与标签

## 1. 入库适配器接口

每种格式提供一个 `memfw.history.sources.base.Reader`：

- 属性 `agent`：规范 app 名；属性 `default_roots`：相对 HOME 的候选根目录。
- `sessions(root: Path) -> Iterator[SessionLocator]`：只枚举可识别的会话，输出稳定 `key`、`session_id`、可选 `fingerprint`；不读其他目录。
- `read(locator, *, after=-1) -> Iterator[ConversationRecord]`：按 offset 顺序输出增量记录。
- `ConversationRecord` 固定字段：`agent/session_id/offset/turn/role/text/timestamp/tool_calls/cwd/project/model/origin/parent_session`。
- `SessionLocator` 固定字段：`agent/path/key/session_id/extra/fingerprint`。
- `StoreRoot(path, origin)` 区分 interactive 与 worker；labels 合并规则保持 `interactive|worker|automated|subagent`。
- 新 agent 只需新增 Reader 并加入 `READERS`；`ConversationStore.ingest`、worker、查询和 handoff 不改。

## 2. 当前格式盘点（只看公开格式与计数）

注册表共 **15 个 Reader、13 类 agent 格式**：

| agent / Reader | 输入格式 | 状态 |
|---|---|---|
| claude | projects JSONL，message blocks | 已接；含 subagent/headless 标签 |
| codex | dated rollout JSONL payload | 已接；含 exec/subagent 标签 |
| kimi | state.json + wire.jsonl | 已接；含 main/subagent |
| kimi-desktop | 内嵌 Kimi wire.jsonl | 已接；独立桌面 Reader |
| grok | chat_history/events/summary JSON | 已接；含 headless/subagent |
| cursor | chats SQLite blobs + roots | 已接；含 task subagent |
| cursor-ide | composer state.vscdb + workspace JSON | 已接；独立 IDE Reader |
| deepseek | zstd session.v4 JSONL | 已接；含 goal/schedule/subagent |
| minimax | manifest + messages JSONL + optional runtime SQLite | 已接；`mmx` 无本地 store，不接 |
| glm | ZCode SQLite 或 zcode-cli JSON/JSONL | 已接两种布局 |
| stepfun | session JSONL | 已接 |
| opencode | SQLite 或 JSON file store | 已接三种布局 |
| gemini | chats JSONL/JSON record log | 已接；含 rewind/edit |
| antigravity | brain transcript JSONL + summaries SQLite | 已接；opaque PB 不读 |
| qwen | chats/subagents JSONL | 已接；含 archive/subagent |

限制：Kimi 普通网页聊天不在本地；`mmx` 没有可读取的本地会话库；这些不是内核缺字段，而是来源没有本地数据。

## 3. 统一查询接口

- `list_sessions(root/store/as_app/app_name/since/limit/offset/with_archive_state/archived_only)`：返回 `sessions/next_offset/notice`（CLI `memfw conversations list` 另附 `as_app` 为规范调用方 app 名）；每项为 `SessionInfo` 字段。
- `search(query, root/store/as_app/app_name/since/limit/offset/mode/task_type/outcome/project/component/intent_like/windows/window_turns/max_bytes)`：默认模式返回 `results/next_offset/notice`，每项含 `ref/app/session_id/offset/role/ts/snippet`；two_stage 返回 ranked sessions、summary、tags、degraded 和窗口。
- `get(session_id, root/store/as_app/app_name/start/end/max_bytes)`：返回 `session/turns/truncated/next_start/notice`；turn 含 `index/ref/role/ts/text/withheld/tool_calls`。
- 所有格式共用 `SqliteStoreSource` 和 `SessionInfo/Turn`，调用方不接触原始 agent 格式。

### 3.1 中文分词、查询策略与 `simple` FTS5 扩展

- **`simple` 扩展（v0.7.1）优先与离线回退**：
  - 环境变量：`MEMFW_SIMPLE_PATH` 指定 SQLite `simple`（`SIMPLE_VERSION = "0.7.1"`）动态库路径；`MEMFW_USE_SIMPLE` 默认启用（设 `0`/`false`/`no`/`off` 可显式关闭）。
  - 加载方式：`load_simple(connection, path)` 临时开启 `connection.enable_load_extension(True)`，加载后在 `finally` 中关闭；失败抛出 `SimpleUnavailable`，回退原因记为 `"simple_unavailable"`。
  - 当 `simple` 与 FTS5 `tokenize = 'simple'` 可用时，`ConversationStore.ingest` 维护可丢弃侧车索引 `<store>.simple-fts`（0600，仅存非 `withheld` 文本；`reredact --apply` 改写主库时删除该侧车避免旧密文残留）；无侧车或只读fixture库上在有界行数内使用 `:memory:` `tokenize = 'simple'` FTS5。
  - 当 `libsimple` 不可用（默认离线 / CI 环境）时，自动回退到 `jieba` 分词：仅对连续 CJK 片段分词（保留 `conv-v2`、`src/...`、`C++` 等非 CJK 技术标识符完整），过滤标点、高噪声中文虚词/疑问词/对话元词（如 `上次/那次/这次/什么/为什么/怎么/时候/的/对话/讨论/了` 等）及单字 CJK 颗粒；若全部被过滤则回退保留非停用词或非标点词元，避免合法单词检索变空。
- **匹配与排序规则**：
  - 纯非 CJK 查询：保持原有按空白拆词的全词严格 `AND`（不回退 `OR`，`%`/`_` 字面转义）。
  - 含 CJK 查询：默认模式与 `mode="two_stage"`（含 `embedder=None` 纯词法路径）共用同一策略——**「全部命中优先、按覆盖度重排（AND -> OR-ranked）」**：
    1. 先检查是否存在同时命中全部内容词元的 turn（`EXISTS` 全表范围检查，保证分页 `offset` 稳定）；若存在则仅返回全命中结果（`simple` FTS5 按 `bm25` + 时间倒序；回退路径按时间倒序）。
    2. 若全词 `AND` 零命中且内容词元数 `> 1`，回退为 `OR` 匹配并按**命中词元覆盖度降序**（`_coverage DESC`）、其次时间倒序（`memfw_ts_key(ts) DESC, agent, session_id, offset`）重排。
    3. 负对照（无任何内容词元命中）严格返回空列表 `[]`。

### 3.2 公开查询接口与 Grok `ConversationRecallProvider` 集成契约

- `memfw.conversations` 公开导出（并与 `memfw.recall.simple_fts` 约定对齐）：
  - `SIMPLE_VERSION = "0.7.1"`、`SimpleUnavailable`
  - `load_simple(connection, path) -> None`
  - `segment_with_library(query, path=None, *, loader=None) -> str`（调用 `SELECT simple_query(?)`）
  - `prepare_query(query, segment=None) -> tuple[str, str]`（成功返回 `(segmented, "")`，不可用返回 `(query, "simple_unavailable")`）
  - `plan_conversation_query(query, *, max_terms=8, path=None, loader=None) -> ConversationQueryPlan`
  - `conversation_query_terms(query, *, max_terms=8, path=None, loader=None) -> list[str]`
- `ConversationRecallProvider`（`memfw.recall.conversations_provider`）集成契约：
  - 先经 `prepare_query(query, segment)`；若 `simple_unavailable`，将原始 `query` 原样传入 `ConversationShare.search(query, limit=limit)`（由 `SqliteStoreSource` 走 `jieba` + `AND -> OR-ranked` 命中并返回）；若返回 `simple_query` FTS5 表达式或空格分词串，`SqliteStoreSource` 均兼容解析并在 `results` 中返回标准 `ref`（`app:session_id@offset`）。
  - 调用方只消费 `results[i]["ref"]` 构造 `Candidate(ref=ref, ref_kind="path", extra={"kind": "conversation"})`，不向候选元数据复制会话原文或 `snippet`。

## 4. 统一 handoff 包（0.5.1 会话卡片）

`handoff(session_id, root/store/as_app/app_name/for_agent/max_bytes)` 的顶层键至少包含：

- `notice`
- `kind = "handoff"`
- `for_agent`
- `source`：SessionInfo 加 `turns_read/turns_start`
- `system` 至少包含 `label`、`goal`、`files_touched`、`decisions`、`open_questions`、`recent_turns`。0.5.1 另在 `system` 里固定有 `files`、`evidence_refs`、`next_step`、`constraints`。
- `truncated`

0.5.1 新增的三个顶层键也在包里：`schema`、`redaction_policy`、`omitted_fields`。`model_summarized: {label, summary}` 仍是可选键。

`recent_turns` 每项固定 `ref/role/ts/text/withheld`。隐私检查、大小裁剪和目标 app 权限对所有格式一致。

## 5. conv-v2 摘要与标签

- `summary`：经过脱敏的会话摘要。
- `tags`：固定含 `task_type/outcome/project/components/intent`；`project/components` 为列表，其余为字符串。
- `task_type`：`dev|review|debug|plan|ops|research|chat|other`。
- `outcome`：`done|blocked|abandoned|ongoing|unknown`。
- 存储另保留 `prompt_version/model/created_at/tokens_in/tokens_out`；查询标签过滤对所有 agent 一致。

## 6. 新格式契约验证

用一个完全虚构的新 agent JSONL 格式和独立 Reader 证明：只注册 Reader 即可完成 ingest、list/search/get/handoff；内核文件不需要为新格式增加分支。契约测试同时检查固定字段、计数、offset 和 handoff 顶层键。
<!-- MILESTONE:CONTRACT -->

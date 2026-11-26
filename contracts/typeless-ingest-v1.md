# Typeless Local Conversation Ingest v1 契约

> Milestone W2（`typeless-ingest-v1`）。只读接入 Typeless 本地 `history_v2` SQLite 数据库（`agent = "typeless"`），默认 `local-private`、零网络与零云端模型调用、只允许产出记忆候选（永不产出元认知规则）。

## 1. Reader 注册与协议（`memfw.history.sources.typeless`）

`TypelessReader` 严格实现 `memfw.history.sources.base.Reader` 协议，并在 `memfw.history.sources.READERS["typeless"]` 注册（别名 `ALIASES["typeless-app"] = "typeless"`）：

- `agent = "typeless"`
- `parser_version = "1"`
- `append_only = False`
- `default_roots = ("Library/Application Support/Typeless", ".config/Typeless")`（相对 `HOME`，绝不以 `/` 开头）
- `cloud_allowed = False`（模块常量 `CLOUD_ALLOWED = False`）
- `default_privacy = "local-private"`（模块常量 `DEFAULT_PRIVACY = "local-private"`）

> **集成说明**：将 `typeless` 注册进 `READERS` 后，已注册 Reader 数量由 15 变为 16；既有测试 `tests/test_history_sources.py::test_registry_covers_every_worker_cli` 硬编码了旧的 15 个 agent 集合，需在主线集成时同步更新该测试集合。

## 2. 数据库发现与只读打开

- `sessions(root: Path) -> Iterator[SessionLocator]`：
  - 若 `root` 不存在、不是目录或是 symlink，返回空。
  - 通过 `walk_files(root, (".db", ".sqlite", ".sqlite3"))` 与 `inside(root, path)` 发现非 symlink 的常规数据库文件（按确定性排序；若同目录下存在 `typeless.db` 则同序处理）。
  - 仅通过 `memfw.history.sources.base.open_sqlite_readonly(path)` 只读打开，不写入、不建锁、不迁移、不在干净目录创建 sidecar 文件，并在 `finally` 中关闭连接。
  - 检查 `sqlite_tables(connection)` 是否存在 `history_v2`，以及 `PRAGMA table_info('history_v2')` 是否包含必需列 `refined_text`。缺失表、缺 `refined_text` 列、损坏文件或非 SQLite 文件一律静默跳过（返回空迭代器，不抛未捕获 `sqlite3.Error`）。

## 3. 列白名单、行排序与过滤（`history_v2`）

### 3.1 只读列白名单

SQL 查询仅允许读取白名单列（按 `PRAGMA table_info('history_v2')` 实际存在列裁剪）：

- 必需列：`refined_text`
- 推荐列：`created_at`、`audio_context`
- 可选行序/过滤列：`id`、`updated_at`、`status`、`mode`、`deleted`、`is_deleted`、`deleted_at`
- 永不查询或读取：`debug_info`、`mic_device`、`mic_device_info`、`client_metadata`、`audio_local_path`、`audio_metadata`、`user_id`、`Recordings/`、`app-storage.json`。

### 3.2 单调排序与 `offset`

- 标准 SQLite 表使用 `ORDER BY rowid ASC`，每行 `offset = rowid`（正整数，严格单调递增；若出现负整数 `rowid` 则跳过以保证 `offset >= 0`）。
- 若目标表声明为 `WITHOUT ROWID`（探测 `SELECT rowid FROM history_v2 LIMIT 0` 报 `OperationalError`），回退按 `(created_at, id)` / `id` / `created_at` 升序排列，并以非跳过行的 0-based 行序作为 `offset`。

### 3.3 空行、已删除与不可读行容错

以下行在 `sessions()` 计数/指纹和 `read()` 输出中一律跳过：

1. `refined_text` 为 `NULL`、非文本（`bytes` 按 UTF-8 replace 解码；其他非字符串类型跳过）、去首尾空白后为空。
2. `refined_text` 为带 `"_encrypted": true` 或 `"encrypted": true` 的 JSON 密文信封。
3. 存在 `deleted` 或 `is_deleted` 列且值为真（`1`、`True`、`"true"`），或存在 `deleted_at` 列且非空。
4. 存在 `status` 列且小写去空白后属于 `{"dismissed", "error", "deleted", "failed", "cancelled", "canceled"}`。

## 4. `audio_context`（JSON / 纯文本）与有界长度限制

### 4.1 长度上限

- `MAX_TEXT_CHARS = 16_000`（单条 `ConversationRecord.text` 上限；SQL 层先对文本列截取不超过 `65_536` 字符，超大 BLOB 跳过，防止大字段内存放大；超大 BLOB 阈值 (Leo 2026-11-25, 070-N20)：BLOB 长度超过 `65_536` 字节即跳过，与文本列截取上限一致）。
- `MAX_AUDIO_CONTEXT_INPUT_CHARS = 65_536`
- `MAX_AUDIO_CONTEXT_SUMMARY_CHARS = 1_024`
- `MAX_FIELD_CHARS = 512`（`cwd`、`project` 等字段上限）

### 4.2 `audio_context` 解析规则

- `None`、空/纯空白、`"{}"`、`"[]"`：忽略，不附加后缀。
- 加密信封（JSON 对象含 `"_encrypted": true`、`"encrypted": true`，或含 `"_key"`、`"_data"` 任一个）：严格忽略，永不输出密文或密钥到任何字段。（Leo 2026-11-25, 070-N18：只有 `_key` 或只有 `_data` 的对象也按加密信封整体忽略，不当明文 JSON 渲染进摘要。）
- 解码层数 (Leo 2026-11-26, 070-N18)：被 JSON 字符串多层编码的内容要逐层解开，直到不再是 JSON 字符串为止；每一层都要按上面的加密信封规则检查。最多解 64 层，超过 64 层时按 fail-closed 整条忽略 `audio_context`，并记录原因码 `audio_context_too_deep`，不能当成明文保留。在 64 层以内，合法明文无论出现在第几层都要保留。
- 括号嵌套深度 (Leo 2026-11-26, 070-N18)：上面的「层」指 JSON 字符串编码层，不是括号嵌套。另设一个与解释器版本无关的括号嵌套上限：任一层解码出的 JSON 里，数组/对象嵌套超过 512 层时，同样按 fail-closed 整条忽略 `audio_context`，原因码 `audio_context_too_deep`（附 `limit=nest_depth`；编码层超限附 `limit=decode_layers`）。512 层以内的合法明文照常保留。实现不得依赖解释器的递归上限（`RecursionError` 只能作兜底），3.11 与 3.14 的行为必须一致。
- 损坏 JSON（以 `{` 或 `[` 开头但 `json.loads` 失败）：容错忽略 `audio_context`，保留 `refined_text` 本身，不抛异常。
- 明文 JSON 对象（`dict`）：
  - `cwd` 取首个非空字符串字段 `cwd` / `workspace` / `workspace_path` / `working_dir`（截断至 `MAX_FIELD_CHARS`）。
  - `project` 取首个非空字符串字段 `project` / `project_name` / `repo`；为空时若 `cwd` 非空则取 `PurePosixPath(cwd.rstrip("/")).name`（截断至 `MAX_FIELD_CHARS`）。
  - 「非空」的含义 (Leo 2026-11-25, 070-N17)：字段值去首尾空白后为空即算空，继续回退到下一个字段；纯空白不算非空。
  - 过滤空值与嵌套加密对象后渲染为单行摘要（`key: value; ...`，截断至 `MAX_AUDIO_CONTEXT_SUMMARY_CHARS`）。
- 明文非 JSON 文本或 JSON 数组/字符串：去空白并渲染为单行摘要，截断至 `MAX_AUDIO_CONTEXT_SUMMARY_CHARS`。
- 当存在非空摘要时，拼接在 `refined_text` 之后：`f"{refined_text}\n[audio_context] {summary}"`；整体严格截断在 `MAX_TEXT_CHARS` 以内（优先保留 `refined_text`）。无摘要时 `ConversationRecord.text` 等于清洗后的 `refined_text`。

## 5. 会话分组、指纹与增量游标（`after = -1`）

- 时间戳使用 `memfw.history.sources.base.iso_timestamp(created_at)` 归一化为 UTC ISO-8601 字符串。
- 按归一化 UTC 日期分组：`session_id = f"typeless:{ts[:10]}"`（匹配 `YYYY-MM-DD`），缺失或无法解析日期时为 `"typeless:undated"`。
- `SessionLocator`：
  - `agent = "typeless"`
  - `path = db_path`
  - `key = f"{relative_key(root, db_path)}#{session_id}"`
  - `session_id = session_id`
  - `extra = {"session_id": session_id}`
  - `fingerprint`：该库该 `session_id` 所有有效行 `(offset, id, created_at, updated_at, text_sha256, audio_context_sha256, status, mode)` 的确定性 SHA-256 摘要前 24 位十六进制字符。数据库无有效行时 `sessions()` 不产出 locator。
- `read(locator, *, after: int = -1) -> Iterator[ConversationRecord]`：
  - `locator.session_id` 非空时仅读取该会话行；为空时读取库内全部有效行（使用各自 `typeless:<date>`）。
  - 对该会话有效行按 `offset` 升序从 `0` 起编排 `turn`，仅产出 `offset > after` 的记录。
  - `role = "user"`；若 `mode` 去首尾空白并小写后等于 `"voice_translation"`（Leo 2026-11-25, 070-N20）则 `model = "typeless:translation"`，否则 `""`；`tool_calls = ()`、`origin = ""`、`parent_session = ""`。
  - 支持与 `ConversationStore.ingest` 端到端增量入库、写时脱敏（`has_secret` / `redact`）与重读去重。

## 6. 隐私、零云端与记忆候选边界

### 6.1 隐私与零云端不变量

- 默认隐私级别恒为 `DEFAULT_PRIVACY = "local-private"`。
- `CLOUD_ALLOWED = False`，`typeless_cloud_allowed(config=None)` 恒返回 `False`——即使配置中开启了 `conversations.cloud: true` 或启用了云端 backend，本适配器及候选构造器也 **绝不** 调用云端模型或发起任何网络请求（全程零 `socket` / HTTP 调用）。

### 6.2 纯函数候选生成（只产出记忆候选，永不产出元认知规则）

提供纯函数（无磁盘/网络副作用）：

- `memory_candidate_payload(record, *, title=None, tags=(), privacy=None, cloud_enabled=False) -> dict[str, Any] | None`
- `memory_candidates_from_records(records, *, title=None, tags=(), privacy=None, cloud_enabled=False) -> list[dict[str, Any]]`
- `to_ingest_item(payload) -> memfw.ports.types.IngestItem`

契约约束：

1. 仅接受 `record.agent == "typeless"` 的 `ConversationRecord`（否则抛 `ValueError`）。
2. 若 `record.text` 为空白，或 `has_secret` 命中 `text` / `cwd` / `project`，返回 `None`（绝不输出含密钥的候选）。
3. `title` 与 `body` 经过 `memfw.history.redact.redact` 脱敏，分别截断至 `MAX_CANDIDATE_TITLE_CHARS = 120`、`MAX_CANDIDATE_BODY_CHARS = 4_000`。
4. `privacy` 默认 `"local-private"`；传入 `None`、空串或非法值时 fail-closed 回退为 `"local-private"`。
5. 输出载荷固定为记忆候选格式，**永不**产出 `memfw-meta-rule/1` 或任何元认知规则候选：
   - `schema = "memfw-memory-candidate/1"`
   - `candidate_kind = "memory"`
   - `type = "candidate"`
   - `authority = False`
   - `privacy = <resolved_privacy>`（默认 `"local-private"`，同时写入顶层与 `metadata.privacy` 及 `privacy:<level>` tag）
   - `source = "typeless"`
   - `epistemic = "experience"`、`causal = "none"`
   - `external_ref = f"conversation:typeless/{record.session_id}@{record.offset}"`
   - `evidence = [external_ref]`
   - `metadata["cloud_allowed"] = False`（即便传入 `cloud_enabled=True` 也只在本地纯转换，不发云端）

## 7. 检查点与测试边界

- **严禁读取真实数据**：开发与测试期间**禁止**读取、stat、列出或打开 Leo 的真实 Typeless 数据库或 `~/Library/`、`~/.local/` 下任何真实路径；所有测试只能在 `pytest` `tmp_path` 中构造合成 SQLite `history_v2` 数据库并阻断网络。
- **上线检查点**：将本适配器接入真实本地 `~/Library/Application Support/Typeless/typeless.db`、在共享策略中设置可见性或接入异步 worker 前，必须经过 **Leo 显式确认检查点**（默认保持 `local-private`、不自动采集、不向其他 app 公开、不上云）。
<!-- MILESTONE:CONTRACT -->

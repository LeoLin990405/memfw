# memfw-adapter-ocr-ingest

面向 `memfw` 的本地 OCR 笔记暂存摄入（staged ingestion）外部适配器包：通过本地 MCP stdio OCR 服务将 PDF 与图片转为可审阅的 Markdown 候选文件，配合只追加账本（append-only `ledger.jsonl`）与显式人工审批，安全写入知识库。

> **角色边界（Charter §2 #10）**
>
> **Agent 只能运行 `add` 和 `list`；将候选写入知识库的 `approve`（以及 `reject`）只能由人执行。**

## 架构与约束

- **独立外部包**：包名为 `memfw-adapter-ocr-ingest`（导入名 `memfw_adapter_ocr_ingest`），仅依赖 `memfw-mcp-stdio` 与 `PyYAML`，不修改 `memfw` 核心代码，`memfw` 也不导入本包。
- **零自发网络请求**：本适配器自身不建立任何网络连接，仅通过本地 stdio 子进程与配置的 MCP OCR 服务通信。
- **默认私有与最小权限**：默认隐私级别为 `local-private`（合法标准值：`public`、`shared`、`local-private`）；暂存目录与锁/账本/候选文件统一采用 `0700`（目录）和 `0600`（文件）权限。
- **支持格式**：本地 PDF（`.pdf`）与图片（`.png`、`.jpg`、`.jpeg`、`.tif`、`.tiff`、`.bmp`）；其他扩展名 fail-closed 返回 `unsupported_type`。

## 安装与本地配置

### 安装

```bash
uv pip install -e packages/adapters/memfw-adapter-ocr-ingest
```

或构建 wheel：

```bash
uv build --wheel --package memfw-adapter-ocr-ingest
```

安装后提供 CLI 命令 `memfw-ocr-ingest`。

### 本地配置示例

可将常用参数写入本地 YAML 配置文件（例如 `ocr-ingest.yaml`，最大 1 MiB，支持通过 `--config <config.yaml>` 传入；CLI 参数优先级高于配置文件）：

```yaml
candidates_dir: <candidates-dir>
server_command:
  - <ocr-server-bin>
async_pages: 50
poll_seconds: 10
job_timeout: 7200
min_chars_per_page: 200
privacy: local-private
```

字段说明：

| 字段 | 默认值 | 说明 |
|---|---|---|
| `candidates_dir` | （必填） | 候选暂存目录与 `ledger.jsonl` 所在目录（自动设为 `0700`） |
| `server_command` | （必填） | 本地 MCP stdio OCR 服务的启动命令数组 |
| `async_pages` | `50` | 无文字层 PDF 页数超过该阈值时走异步任务提交与轮询 |
| `poll_seconds` | `10` | 异步任务状态轮询间隔（秒） |
| `job_timeout` | `7200` | 异步 OCR 任务总超时时间（秒） |
| `min_chars_per_page` | `200` | 低于该每页字符数均值时在候选中标记 `quality: low` |
| `privacy` | `local-private` | 候选与入库 sidecar 的默认隐私分类 |

## CLI 用法

所有子命令均支持 `--config <config.yaml>` 与 `--json`（结构化输出），失败时向 stderr 输出封闭词表 JSON（`{"reason": "<code>"}`），绝不回显正文或敏感路径。

### 1. 暂存候选（Agent 或人可执行）

```bash
memfw-ocr-ingest add path/to/chapter-01.pdf \
  --candidates-dir <candidates-dir> \
  --server-command <ocr-server-bin>
```

常用可选参数：
- `--privacy <public|shared|local-private>`：覆盖默认隐私级别
- `--title <title>`：显式指定标题（用于生成稳定的笔记 slug）
- `--async-pages <N>` / `--poll-seconds <S>` / `--job-timeout <S>` / `--min-chars-per-page <N>`：覆盖阈值
- `--force`：在源文件已存在相同 SHA-256 记录时强制生成新候选并标记 `supersedes`
- `--json`：以 JSON 格式输出结果

### 2. 列出待审候选（Agent 或人可执行）

```bash
memfw-ocr-ingest list --candidates-dir <candidates-dir> --json
```

列出 `<candidates-dir>` 中尚未审批的候选 ID、标题、来源页数、隐私级别及 `quality` 标记，供人工检查。

### 3. 人工审批入库（仅限人执行）

```bash
memfw-ocr-ingest approve <id> \
  --candidates-dir <candidates-dir> \
  --notes-root <notes-root> \
  --vault <vault> \
  --dest <subdir>
```

将 `<id>`（16 位小写十六进制候选 ID）对应的候选写入 `<notes-root>/<subdir>/<slug>.md`，同步写入 `catalog-store-v1` sidecar，并在 `<candidates-dir>/ledger.jsonl` 追加 `approved` 记录。

### 4. 人工拒绝候选（仅限人执行）

```bash
memfw-ocr-ingest reject <id> --candidates-dir <candidates-dir>
```

将候选移入垃圾暂存区并在 `ledger.jsonl` 追加 `rejected` 记录。

### 5. 更新目录并接入 Recall

审批完成后，运行 `memfw` 核心的目录构建命令，使新入库笔记进入 catalog 并可被 recall 检索：

```bash
memfw catalog build --vault <vault> --notes-root <notes-root>
```

## 与现有整书处理流水线配合

对于整本扫描书籍 PDF，不建议将整书一次性作为一个大文档直接入库，推荐与现有整书流水线按以下顺序配合：

1. **先按章节切分整书 PDF**：使用现有切分脚本或 PDF 工具将整书按章拆分为独立文件（如 `path/to/chapter-01.pdf`、`path/to/chapter-02.pdf` 等）。
2. **逐章执行 `add` 暂存**：对每个章节 PDF 依次运行：
   ```bash
   memfw-ocr-ingest add path/to/chapter-01.pdf \
     --candidates-dir <candidates-dir> \
     --server-command <ocr-server-bin>
   ```
3. **列出候选并排查低质量章节**：运行 `memfw-ocr-ingest list --candidates-dir <candidates-dir> --json`，重点检查标记为 `quality: low`（平均每页字符数低于 `min_chars_per_page`）的章节，必要时重新扫描/调整预处理后使用 `--force` 重新暂存。
4. **由人逐章审批或拒绝**：审阅每个章节候选的内容与目标路径后，由人逐章执行 `approve`（写入对应 `<subdir>`）或 `reject`。
5. **重建目录**：整批审批结束后执行 `memfw catalog build --vault <vault> --notes-root <notes-root>` 完成索引刷新。

## 安全保证

- **基于来源 SHA-256 去重**：`add` 计算源文件 SHA-256 并检查账本与现有候选；若已存在相同源文件则默认返回 `duplicate` 状态而不重复生成。需要重新识别覆盖旧版本时显式传入 `--force`，新候选会记录 `supersedes` 指向先前记录。
- **绝不覆盖人工编辑过的笔记（`target_modified`）**：`approve` 写入目标笔记前会核对目标文件当前内容的 SHA-256 与账本中上次 `approved` 记录的 `note_sha256`；若人工已修改过目标笔记（或存在未经账本追踪的同名文件），审批会 fail-closed 返回 `target_modified`，保护人工修改不被覆盖。
- **目标路径安全校验（`unsafe_dest`）**：`--dest <subdir>` 仅允许相对路径段；拒绝 `..`、`.`、绝对路径、驱动器前缀、反斜杠、控制字符、空白或空路径段，同时拒绝任何符号链接（symlink）穿越，确保写入严格限制在 `<notes-root>` 之内。
- **符合 `catalog-store-v1` §5 的 Sidecar**：`approve` 在 `<vault>/note-meta/<sha256(rel)>.md` 写入对应元数据 sidecar（其中 `rel` 为 NFC 规范化后的笔记相对路径），固定写入 `tenant: ""`、非空标准 `privacy` 分类以及 `about: []`。
- **拒绝即软归档，永不硬删除**：`reject` 不会永久删除候选目录，而是将其移动到 `<candidates-dir>/_trash/<id>-<UTC timestamp>/`，并在 `ledger.jsonl` 追加 `rejected` 审计事件。
- **并发锁与失败关闭**：对 `<candidates-dir>` 的读写操作通过 `.ledger.lock` 排他文件锁串行化；任何账本损坏、无效配置或候选异常均 fail-closed 退出，不产生半写入状态。

## 离线测试替身（Loopback Test Double）

在无真实 OCR 服务的开发、自动化测试或离线评估场景下，可使用包内自带的本地 MCP stdio 测试替身 `python -m memfw_adapter_ocr_ingest.fake`：

```bash
memfw-ocr-ingest add path/to/chapter-01.pdf \
  --candidates-dir <candidates-dir> \
  --server-command "python -m memfw_adapter_ocr_ingest.fake"
```

该模块仅在本地 stdio 进程内返回确定性的合成 OCR 响应，便于端到端验证 `add` → `list` → `approve` / `reject` 流程。

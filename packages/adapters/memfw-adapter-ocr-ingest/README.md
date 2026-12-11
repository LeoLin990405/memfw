# memfw-adapter-ocr-ingest

面向 `memfw` 的本地 OCR 笔记暂存摄入（staged ingestion）外部适配器包：通过本地 MCP stdio OCR 服务将 PDF 与图片转为可审阅的 Markdown 候选文件，配合只追加账本（append-only `ledger.jsonl`）与显式人工审批，安全写入知识库。

> **角色边界（Charter §2 #10）**
>
> **Agent 只能运行 `add` 和 `list`；将候选写入知识库的 `approve`（以及 `reject`）只提供 CLI，不作为 MCP 工具暴露，只能由人执行。**

## 架构与约束

- **独立外部包**：包名为 `memfw-adapter-ocr-ingest`（导入名 `memfw_adapter_ocr_ingest`），仅依赖 `memfw-mcp-stdio` 与 `PyYAML`，不修改 `memfw` 核心代码，`memfw` 也不导入本包，不向 `memfw --help` 增加子命令。
- **零自发网络请求**：本适配器自身不建立任何网络连接，仅通过本地 stdio 子进程与配置的 MCP OCR 服务通信。
- **默认私有与最小权限**：默认隐私级别为 `local-private`（合法标准值：`public`、`shared`、`local-private`）；新建候选根（含其新建上级目录）与 `<vault>/note-meta/` 目录统一采用 `0700`，锁/账本/候选/附带文件统一采用 `0600`。
- **队列布局**：`<candidates-dir>` 必须位于所有 `<notes-root>` 之外；两者解析后相同或互为祖先时，在加锁与写入前即以 `queue_overlaps_notes`（退出码 `1`）拒绝。
- **支持格式**：本地 PDF（`.pdf`）与图片（`.png`、`.jpg`、`.jpeg`、`.tif`、`.tiff`、`.bmp`）；其他扩展名在启动服务前即以 `unsupported_type`（退出码 `2`）拒绝。

## 安装与本地配置

### 安装

两个包已登记在仓根 `[tool.uv.workspace].members` 中。

1. **构建并安装两个 wheel（干净虚拟环境，Python ≥ 3.11）**：

```bash
uv build --wheel --package memfw-mcp-stdio
uv build --wheel --package memfw-adapter-ocr-ingest
uv pip install dist/memfw_mcp_stdio-*.whl dist/memfw_adapter_ocr_ingest-*.whl
```

（不要加 `--no-deps`：唯一的第三方依赖 `PyYAML==6.0.3` 要一起装上，否则 `memfw-ocr-ingest` 一启动就因缺 `yaml` 失败。完全离线时先把 `PyYAML==6.0.3` 的 wheel 放进本地目录，再加 `--find-links <目录> --offline`。）

2. **仓内可编辑开发安装**：

```bash
uv pip install -e packages/memfw-mcp-stdio -e packages/adapters/memfw-adapter-ocr-ingest
```

安装后提供独立 CLI 入口 `memfw-ocr-ingest`。

### 本地配置示例

可将常用参数写入本地 YAML 配置文件（例如 `ocr-ingest.yaml`，最大 1 MiB，支持通过 `--config <config.yaml>` 传入；CLI 参数优先级高于配置文件）：

```yaml
candidates_dir: <candidates-dir>
server_command:
  - <ocr-server-bin>
ocr_engine: paddle
ocr_lang: en
async_pages: 50
poll_seconds: 10
job_timeout: 7200
min_chars_per_page: 200
privacy: local-private
```

字段说明：

| 字段 | 默认值 | 说明 |
|---|---|---|
| `candidates_dir` | （必填） | 候选暂存目录与 `ledger.jsonl` 所在目录（新建各级目录均设为 `0700`） |
| `server_command` | （必填） | 本地 MCP stdio OCR 服务的启动命令数组 |
| `ocr_engine` | `paddle` | 显式传给 `ocr_pdf` / `ocr_submit` 的引擎（仅接受 `paddle`、`mineru`） |
| `ocr_lang` | `en` | 显式传给 `ocr_pdf` / `ocr_submit` / `ocr_image` 的语言参数 |
| `async_pages` | `50` | 无文字层 PDF 页数严格大于该阈值时走异步任务提交与轮询 |
| `poll_seconds` | `10` | 异步任务状态轮询最小间隔（秒） |
| `job_timeout` | `7200` | 异步 OCR 轮询总超时时间（秒，自 `ocr_submit` 返回起算） |
| `min_chars_per_page` | `200` | 非空白字符均值低于该阈值时在候选中标记 `quality: low` |
| `privacy` | `local-private` | 候选与入库 sidecar 的默认隐私分类 |

`candidates_dir` 不要放在 vault 目录之内（例如 `<vault>/_candidates/`）。memfw 0.8.2 起删除记忆时默认级联清理派生数据（`delete: {cascade_derived: true}`），会扫描 `<vault>/_candidates/` 下的候选文件；放在那里的 OCR 候选（包括 `_trash` 里的）只要引用了被删记忆的 id，就会被标成 `target_deleted`，审批入库后这个标记会写进笔记的 frontmatter。请把候选根放在 vault 之外的独立目录。

## CLI 用法

- **用法/参数错误**（参数缺失或非法、`invalid_id`、`invalid_privacy`、`unsupported_type`、`invalid_config`）：退出码 `2`，stderr 输出单行 `error: <原因词>`（或标准 argparse 错误）。
- **业务/安全/识别拒绝**（`not_found`、`target_exists`、`target_modified`、`publish_conflict`、`publish_in_progress`、`unsafe_dest`、`unsafe_vault`、`unsafe_candidate`、`invalid_candidate`、`queue_overlaps_notes`、`lock_timeout`、`source_changed`、`tool_error`、`ocr_failed`、`job_timeout`、`bad_tool_result`）：退出码 `1`，stdout 为空，stderr 恰好一行 `error: <原因词>`（必要时附带 `replaces=<rel>`、`tool=<name>`、`code=<int>`），绝不回显服务错误原文、正文或本机路径。

### 1. 暂存候选（Agent 或人可执行）

`--server-command` 必须放在命令最后，后面按独立 argv 词原样传入（REMAINDER 接收，不拆引号也不截获后续参数）：

```bash
memfw-ocr-ingest add path/to/chapter-01.pdf \
  --candidates-dir <candidates-dir> \
  --notes-root <notes-root> \
  --server-command <ocr-server-bin> --arg1 val1
```

常用可选参数：
- `--privacy <public|shared|local-private>`：覆盖默认隐私级别
- `--title <title>`：显式指定标题（首尾空白会裁剪，空串/纯空白报错）
- `--ocr-engine <paddle|mineru>` / `--ocr-lang <lang>`：指定 OCR 引擎与语言
- `--async-pages <N>` / `--poll-seconds <S>` / `--job-timeout <S>` / `--min-chars-per-page <N>`：覆盖阈值
- `--notes-root <dir>`：可选、可重复，检查 `<candidates-dir>` 不与任何 notes 根重叠
- `--force`：仅当源文件已 `approved` 且当前无待审候选时重新识别，并在 `candidate.json` 写入 `supersedes`（若仍有待审候选，带 `--force` 仍返回 `duplicate`）
- `--json`：以 JSON 格式输出结果

### 2. 列出待审候选（Agent 或人可执行，严格只读）

```bash
memfw-ocr-ingest list --candidates-dir <candidates-dir> --json
```

按 `low` 质量优先、其次 `created_at` 升序、再按 `id` 升序输出 7 项元数据，绝不输出正文，也不修改任何文件。若检测到未完成发布的候选，stderr 输出 `warning: publish_incomplete <id> ...`，退出码仍为 `0`。

### 3. 人工审批入库（仅限人执行）

```bash
memfw-ocr-ingest approve <id> \
  --candidates-dir <candidates-dir> \
  --notes-root <notes-root> \
  --vault <vault> \
  --dest <subdir>
```

- 将 `<id>`（16 位小写十六进制候选 ID）对应的候选写入 `<notes-root>/<subdir>/<slug>.md`，同步写入 `<vault>/note-meta/<sha256(rel)>.md` sidecar（`0700` / `0600`），并在 `<candidates-dir>/ledger.jsonl` 追加 `approved` 记录（唯一提交点），随后移走待审候选。
- 当目标位置已有笔记且来源哈希不同但 `candidate.json` 的 `supersedes` 指向该路径时，需人工显式传入 `--allow-supersede` 才允许替换（否则以 `error: target_exists replaces=<rel>` 拒绝）。凡是替换了已有笔记（同源重审批或授权的 supersede），成功输出都包含 `replaces: <rel>`。
- 候选 id 必须等于候选 frontmatter `source_sha256` 的前 16 位，否则以 `invalid_candidate` 拒绝。
- 信任边界：候选根（候选、`ledger.jsonl`、发布标记与备份）由 agent 可写，approve 对其中数据只做一致性核对，不能防住能任意改写候选根的 agent；这样的 agent 本来也能直接写 notes 根。备份和标记都可能被伪造，所以人执行 approve 是唯一的信任依据：执行前请自己看过候选内容和目标路径。
- 发布顺序：先在 `<candidates-dir>` 写发布标记 `.publish-<id>.json`（表示「发布未完成」，记下新旧哈希和当时账本的记录条数），再把旧笔记、旧 sidecar 备份为 `.publish-<id>.old-note` / `.old-meta`。目标已存在时，先装 `privacy: local-private` 的过渡 sidecar，再换笔记，再装最终 sidecar；目标是新建的（原先没有笔记也没有 sidecar），先链笔记，再装最终 sidecar（没有 sidecar 的笔记由 catalog 按 `local-private` 处理）。最后追加账本。发布未完成期间 catalog 列出的 privacy 不会比磁盘上那份笔记的 frontmatter 更松，也不会出现「有 sidecar、没有笔记」让整个 catalog 构建失败的状态。
- 若前次发布在提交点前中断（异常或进程被杀），再次运行 `approve`（同一 `--dest`）会先按标记里的哈希核对磁盘：标记写入之后的账本记录里已有这次提交的，只做收尾；未提交的先对发布前状态做 Q-A10 检查，再恢复成发布前的字节，然后重新完整发布。磁盘字节与标记都对不上（例如被人改过）则以 `publish_conflict` 停下且不做任何修改，这时按下面「发布中断后卡住时的人工处理」解开。

#### 发布中断后卡住时的人工处理

适用情形：`list` 一直报 `warning: publish_incomplete <id>`，`approve <id>` 一直报 `publish_conflict`（或 `target_modified` / `target_exists`），`reject <id>` 一直报 `publish_in_progress`。常见原因：中断后人改了那份笔记；或中断后另一个候选已经发布到同一路径。工具不会替你决定，下面的步骤由人执行。

1. 停下所有会动这个候选根的进程（agent 的 `add`、别的 `approve`/`reject`）。不要手改 `ledger.jsonl`。
2. 看标记 `<candidates-dir>/.publish-<id>.json`：`path` 是目标的相对路径 `<rel>`，`privacy` 是这次要发布的 privacy，`target_existed_before` 表示目标原先是否存在。对应的文件是笔记 `<notes-root>/<rel>` 和 sidecar `<vault>/note-meta/<sha256(rel)>.md`（文件名是 `<rel>` 的 UTF-8 字节的 sha256）。
3. 处理过程中先把这条 sidecar 的 `privacy` 改成 `local-private`（最严），或者在笔记还在时直接删掉 sidecar（没有 sidecar 的笔记按 `local-private` 处理）。不要留下「有 sidecar、没有笔记」的状态，否则整个 `memfw catalog build` 会失败；删笔记时先删 sidecar，再删笔记。
4. 决定 `<rel>` 上最终要留哪份内容：
   - 留磁盘上现在的内容（例如你改过的版本，或另一个候选已发布的版本）：不用动笔记，核对笔记 frontmatter 的 `privacy` 后再设 sidecar 的 `privacy`：只能等于或严于笔记 frontmatter（`public` < `shared` < `local-private`），不能更松。注意账本不为你手改的内容担保，之后再往这条路径 approve 会按「人改过」报 `target_modified`。
   - 恢复成发布前的版本：`.publish-<id>.old-note` 是发布前的笔记。先核对 `shasum -a 256 .publish-<id>.old-note` 等于 `ledger.jsonl` 里这条路径最后一条 `approved` 记录的 `note_sha256`，对不上就不要用（备份可能被伪造）。对得上再把它复制回原位。`.publish-<id>.old-meta` **不要原样复制回去**（它和标记一样可能被伪造，原样装回等于手工版的 M-a）：打开恢复后的笔记，核对它 frontmatter 的 `privacy`，再把 sidecar 的 `privacy` 设成等于或严于这个值，最后放 sidecar。
   - 目标原先不存在（`target_existed_before: false`）且不想保留这份半发布的笔记：先删 sidecar，再删笔记。
5. 把这个候选在 `<candidates-dir>` 里的 `.publish-<id>.old-note`、`.publish-<id>.old-meta`，以及 `<candidates-dir>`、`<notes-root>/<dest>/`、`<vault>/note-meta/` 里名字以 `.tmp-publish-<id>-`、`.tmp-note-<id>-`、`.tmp-meta-<id>-` 开头的文件移到别处保存（不要直接删），最后再移走 `.publish-<id>.json`。标记一定最后动。这些文件（尤其 `.old-note`、`.tmp-*`）里有私有正文：存放的目录权限设为 0700（`mkdir -m 700`），不要放进会同步或共享的位置，用完按你的保留规则删除。
6. 运行 `memfw-ocr-ingest list --candidates-dir <candidates-dir>`，确认不再告警；运行 `memfw catalog build` 确认构建成功、这条笔记的 privacy 符合预期。
7. 候选本身还在待审队列里：要发布就重新 `approve`（所有检查重做一遍），不要就 `reject`。

### 4. 人工拒绝候选（仅限人执行）

```bash
memfw-ocr-ingest reject <id> --candidates-dir <candidates-dir>
```

采用两阶段提交（先移入 `_trash/.pending-...`，追加 `rejected` 账本记录，再定名为 `_trash/<id>-<YYYYMMDDTHHMMSSZ>`，同秒冲突依次追加 `-2`、`-3` 后缀）。永不硬删，被拒绝的源文件之后可重新 `add`。

该候选有未完成的发布（存在 `.publish-<id>.json`）时，`reject` 以 `error: publish_in_progress`（退出码 `1`）拒绝，不写任何东西；先运行 `approve` 让它完成或恢复。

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
3. **列出候选并排查低质量章节**：运行 `memfw-ocr-ingest list --candidates-dir <candidates-dir> --json`，重点检查标记为 `quality: low` 的章节，必要时重新处理。
4. **由人逐章审批或拒绝**：审阅每个章节候选的内容与目标路径后，由人逐章执行 `approve`（写入对应 `<subdir>`）或 `reject`。
5. **重建目录**：整批审批结束后执行 `memfw catalog build --vault <vault> --notes-root <notes-root>` 完成索引刷新。

## 安全保证

- **基于来源 SHA-256 去重与源变更检测**：`add` 在启动服务前按 SHA-256 去重；若 OCR 期间源文件被修改，以 `source_changed` 失败且不写候选。
- **绝不静默覆盖人工编辑或异源笔记**：`approve` 按顺序校验账本来源记录、`source_sha256` 与 `supersedes`、`note_sha256`；新目标使用内核原子 `os.link` 防止并发覆盖，同源重审批失败时自动恢复旧笔记与旧 sidecar。
- **路径与非阻塞安全**：拒绝绝对路径、字面 `..`、符号链接、无写者 FIFO 等非普通文件；校验全部在加锁与写入前完成，任何拒绝均保持工作目录逐字节不变。
- **符合 `catalog-store-v1` §5 的 Sidecar**：在 `<vault>/note-meta/<sha256(rel)>.md` 写入四键元数据（NFC `path`、`tenant: ""`、合法 `privacy`、`about: []`）。
- **拒绝即软归档，永不硬删除**：`reject` 以账本为提交点归档到 `<candidates-dir>/_trash/<id>-<UTC>/`，中断后可由下次 `reject` 或 `approve` 自动收尾或回退。

## 离线测试替身（Loopback Test Double）

在无真实 OCR 服务的开发、自动化测试或离线评估场景下，可使用包内自带的本地 MCP stdio 测试替身 `python -m memfw_adapter_ocr_ingest.fake`（注意 `--server-command` 放在命令末尾并按独立词传入）：

```bash
memfw-ocr-ingest add path/to/chapter-01.pdf \
  --candidates-dir <candidates-dir> \
  --server-command python -m memfw_adapter_ocr_ingest.fake --mode scanned-pdf
```

该模块仅在本地 stdio 进程内返回符合 O2 契约的确定性合成 OCR 响应，便于端到端验证 `add` → `list` → `approve` / `reject` 流程。

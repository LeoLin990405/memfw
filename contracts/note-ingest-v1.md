# 笔记确定性路径映射与只读统一分块演练契约 v1 (`note-ingest-v1`, M8)

状态：规范。实现必须遵守本契约，不得反过来改契约迁就代码。

本契约定义 **M8 知识库（notes）入库基础闭环** 的两部分能力：
1. **确定性、不可模糊的笔记路径映射（`memfw.notes.path_map` + `notes_get` 接入）**：当查询/召回返回经 QMD `handelize` 规范化后的路径时，在严格区分大小写与唯一性约束下映射回真实 Markdown 文件；冲突或异常一律 fail closed，绝不猜文件或做模糊搜索；
2. **只读统一分块演练（`memfw.retrieval.note_chunk_dry_run` + CLI）**：基于 [note-chunking-v1.md](file:///Users/leo/conductor-wt/inbox/contracts/note-chunking-v1.md)（`memfw.retrieval.note_chunks.chunk_note`）在不改写索引、不吐出任何正文/标题/路径的前提下统计目录分块分布、导出输入数与固定原因码；真实个人笔记目录演练留待本地执行。

---

## 1. 确定性路径映射（`memfw.notes.path_map`）

### 1.1 `handelize` 与 QMD 2.5.3 对齐原则

`memfw.notes.path_map` 保持纯 Python 标准库实现（不反向导入 `memfw-adapter-qmd` 包，维持可拆卸边界），其 `handelize(path: str) -> str | None` 与 `memfw_adapter_qmd.paths.handelize` 规则严格逐字符等价：
1. 空串或纯空白返回 `None`；
2. 末段去除最后扩展名后不含 `$`、`So`/`Sk`（符号/emoji）或字母数字 `\p{L}\p{N}` 时返回 `None`；
3. 将 `___` 替换为 `/` 后按 `/` 分段；
4. 连续 `So`/`Sk`（可选跟随 `Mn` 组合标记）编码为小写十六进制码点短横线串；
5. 非 `[$ \p{L} \p{N}]` 连续片段折叠为单个 `-` 并剥除首尾 `-`；最后一段保留尾扩展名 `(\.[a-z0-9]+)$`（不区分大小写匹配扩展名后缀，其余部分保留原始大小写）。

测试套件**必须**在同时可导入 `memfw_adapter_qmd.paths.handelize` 的条件下逐条对比（覆盖 ASCII、中文、空格、符号、`___`、emoji 组合、特殊字符文件、扩展名大小写及空/符号文件名）。

### 1.2 严格解析规则与 Fail-Closed 不变式

`NotePathMap` 通过受控目录扫描构建：
- 使用 `os.walk(root, followlinks=False)`，跳过隐藏目录/文件（以 `.` 开头）、所有符号链接目录与文件，以及非 `.md` 文件（受 `max_files` 上限保护）；
- 对每个入库相对路径 `rel`：
  - 记录精确路径集合 `exact_files: frozenset[str]`（区分大小写）；
  - 计算 `h = handelize(rel)`；若 `h is not None`：
    - 若 `h` 已被**不同** `rel2 != rel` 占用，则将 `h` 记入 `ambiguous_handles` 并从 `handle_to_rel` 删除，记录冲突组数；
    - 否则写入唯一映射 `handle_to_rel[h] = rel`。

`NotePathMap.resolve(requested: str) -> PathResolution` 严格按顺序判定（`PathResolution(status, resolved)`）：
1. **不安全路径拦截（`"unsafe"`）**：先清理两端空白与前导 `/`；若为空、包含 `\` 或 `\x00`、含 `..` 路径段或驱动器前缀，返回 `status="unsafe", resolved=None`（绝不做磁盘解析）；
2. **严格大小写精确匹配（`"exact"`）**：仅当规范相对路径精确存在于 `exact_files`（不依赖底层大小写不敏感文件系统），返回 `status="exact", resolved=requested`；
3. **歧义碰撞 Fail-Closed（`"ambiguous"`）**：若 `requested in ambiguous_handles`，返回 `status="ambiguous", resolved=None`——**严禁**按字典序挑一个、按前缀猜测或做大小写折叠回退；
4. **唯一 handelized 精确查找（`"handelized"`）**：仅当 `requested in handle_to_rel`，返回 `status="handelized", resolved=handle_to_rel[requested]`；
   - **禁止二次规范化反推**：绝不对用户输入的错误拼写（如把 `"Week_1_notes.md"` 再 `handelize` 去猜 `"Week 1 notes.md"`）做模糊匹配；
5. **未命中（`"not_found"`）**：其余一律返回 `status="not_found", resolved=None`。

### 1.3 `NotesGateway.notes_get` 接入行为（`src/memfw/notes/mcp.py`）

1. 先执行既有安全检查：空串、含 `..`、`\`、`\x00` 等非法路径抛出 `ValueError("unsafe note path")`；
2. 优先检查严格大小写精确磁盘常规文件（逐段校验真实目录项名称一致，避免 macOS APFS 大小写不敏感误放行，同时通过 `note_file_inside_root` 拒绝符号链接与逃逸路径）；
3. 若精确路径未命中文件，调用 `NotePathMap.from_root(self.root).resolve(rel)`：
   - 仅当 `status in {"exact", "handelized"}` 且 `resolved` 通过 `note_file_inside_root` 与 `self.admitted(resolved)` 校验时，读取并返回 `{"path": resolved, "content": ...}`；
   - 缺失、符号链接、越界、`ambiguous` 歧义碰撞、未通过 `clearance` 准入（`not self.admitted(...)`）**全部**统一抛出相同的 `FileNotFoundError(rel)`（原始 `rel`），**绝不**泄露碰撞、目录结构或受限笔记存在性。

---

## 2. 只读统一分块演练（`memfw.retrieval.note_chunk_dry_run`）

### 2.1 架构层级与只读约束

- 模块位置：`src/memfw/retrieval/note_chunk_dry_run.py`（`L1-read`），仅依赖标准库、`memfw.notes.path_map`（`L1-projection`）与 `memfw.retrieval.note_chunks`；
- 只读保证：绝不新建/修改 `.memfw-notes.sqlite` 或任何笔记文件，绝不发送网络/嵌入请求；打开常规 `.md` 文件强制使用 `O_RDONLY | O_NOFOLLOW` 并校验 `os.fstat`；跳过隐藏条目、符号链接目录/文件与超过 `max_file_bytes` 的超大文件。

### 2.2 零正文安全输出格式（`note-chunk-dry-run/1`）

`dry_run_note_chunks(root: Path, *, max_files: int | None = None, max_file_bytes: int = 2 * 1024 * 1024) -> dict[str, Any]` 对每篇合规笔记调用 `chunk_note(rel, text)` 并返回纯统计 JSON：

```json
{
  "schema": "note-chunk-dry-run/1",
  "root_hash": "sha256:0123456789abcdef",
  "files": {
    "scanned": 10,
    "chunked": 8,
    "empty": 1,
    "skipped": 1,
    "errors": 0,
    "truncated": false
  },
  "chunks": {
    "total": 24,
    "min_chars": 42,
    "median_chars": 310,
    "p95_chars": 1080,
    "max_chars": 1190,
    "over_max_chars": 0,
    "under_min_chars": 0,
    "heading_depths": {"0": 2, "1": 8, "2": 14},
    "by_privacy": {"public": 10, "shared": 14}
  },
  "exports": {
    "qmd_inputs": 24,
    "bm25_inputs": 24,
    "qdrant_inputs": 24,
    "pageindex_notes": 2,
    "pageindex_nodes": 7
  },
  "collisions": {
    "ambiguous_handles": 0,
    "colliding_files": 0
  },
  "reason_codes": {
    "empty_note": 1,
    "symlink_skipped": 1
  }
}
```

固定原因码集合（键按字典序输出，仅含出现次数 `> 0` 的原因码）：
- `symlink_dir_skipped`（跳过符号链接目录）
- `symlink_skipped`（跳过符号链接或非常规文件）
- `hidden_skipped`（跳过 `.` 开头隐藏目录或文件）
- `non_markdown`（跳过非 `.md` 文件）
- `too_large`（跳过超过 `max_file_bytes` 文件）
- `unreadable`（文件读取或解码失败）
- `empty_note`（有效文本分块结果为空）
- `path_collision`（`handelize` 后存在路径冲突的句柄数）

**严禁出现**：笔记正文、笔记标题、标题文案（只输出层深 `"0".."6"` 计数）、笔记相对文件名、绝对根目录路径（只输出 `root_hash`）。

---

## 3. CLI 接口（`src/memfw/cli.py`）

在 `memfw notes` 子命令组下新增两个只读子命令：
1. `memfw notes resolve-path [--root DIR] <PATH>`：
   - 调用 `NotePathMap` 校验与解析 `<PATH>`；
   - 成功（`status in {"exact", "handelized"}`）输出 `{"status": ..., "resolved": ...}` 并返回 `0`；
   - `unsafe` / `ambiguous` / `not_found` 输出固定状态 JSON `{"status": ..., "resolved": null}` 并以退出码 `2` fail-closed 退出（绝不泄露候选路径）；
2. `memfw notes chunk-dry-run [--root DIR] [--max-files N] [--max-bytes N]`：
   - 调用 `dry_run_note_chunks` 输出 `note-chunk-dry-run/1` 纯统计 JSON；根目录不存在、为符号链接或非常规目录时以退出码 `2` 报错退出且不外泄内部路径详情。

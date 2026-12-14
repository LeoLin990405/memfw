# design: fix-related-projection-staleness

> Target: `0.8.3-a` | Base: `STAGING_BASE` (`d1d53cbb`, integrating `v0.8.2` `4438e615` + `sliceA-r8` + `sqlitesnap` + `datebombs`)
>
> 〔事实〕＝实测代码与运行输出；〔设计假设〕＝实现依据的设计前提；〔待验证〕＝交付前由测试验证。

---

## 1. 问题与现状调用链（五问之 1：解决什么问题？不改会怎样？）

〔事实〕`memfw memory-related` 存在三个入口，均调用 `RelatedIndex.related()` 读取派生库 `related_items` 中的 `title`、`path` 字段，vault 仅用于判断可见性（`visible_related_rows`）：

```
CLI memfw memory-related <id> [--related-db F] [--root R] [--limit N=10]      cli.py:1806 (v0.8.2: 1635)
 ├ MEMFW_MCP_CLEARANCE 空/未设 ──► RelatedIndex(F).related("memory", id, limit=N)   cli.py:1837 (v0.8.2: 1666)
 │                                  └ json.dumps(indent=2)，无 try；异常 → rc 1 + traceback
 └ 非空 ──► _cleared_memory_related                                              cli.py:1845 (v0.8.2: 1674)
      ├ related_clearance_enabled(_repo(root).read_config())   false → 回到上一行 cli.py:1867-1874
      ├ _cli_runtime(R)；id 校验；repository.get + require_visible               cli.py:1876-1895
      ├ RelatedIndex(F).related(..., limit=sys.maxsize, tenant=…)   ← 读全部邻居  cli.py:1896-1898
      ├ title/path 类型校验；visible_related_rows 过滤；[:N]                       cli.py:1899-1908
      └ 异常 → fail("related_unavailable") 一行 rc 2                               cli.py:1911-1914

原生 MCP memory_related ─► Runtime.related ─► related_memories                    memories.py:239 (v0.8.2: 229)
      require_visible；limit 夹到 [1,50]；RelatedIndex(root/.memfw-related.sqlite).related(limit=50, tenant=…)
      visible_related_rows                                                        memories.py:266 (v0.8.2: 260)
      异常 → protocol.py:288-299 → isError，sqlite3.Error 转 "internal error (details in server log)"
Fleet MCP memory_related ─► 同上（server.py:269-278 合并处理表 + _wrap_compat_arg_guard）

RelatedIndex.related()                                                           related.py:655
      sqlite3.connect（读写）；缺 tenant/scope 列 → ALTER TABLE                     :668-678
      outgoing / incoming 两条 SELECT … LEFT JOIN related_items，无 ORDER BY       :696-707
      _check_semantic_evidence([*outgoing, *incoming])                            :709
      item.title/path ← related_items 行；score = max(0.0, float(row.score))      :718-735
      sorted(-score, source, id)[:limit]                                          :736-738
```

若不修改：G6 只解决了「邻居是否可见」，未解决「展示的标题与路径从哪里来」和「只读与统一失败关闭」——改标题未重建或 `--related-db` 跨库会输出陈旧或他库私有标题；读旧 schema 派生库执行 `ALTER TABLE` 改写文件字节；evidence 查询无 `ORDER BY`；MCP 在损坏/被锁/畸形行时报通用 `internal error`；CLI 传 `limit=sys.maxsize` 读取全部邻居；`NaN`/`±Infinity` 原样输出为非标准 JSON。

---

## 2. 方案与取舍（五问之 2：有哪些可行方案？为什么选这个？）

### 备选方案对比

| 方案 | 好处 | 坏处 | 结论 |
|---|---|---|---|
| **A. 只改判定路径 + 新增只读批读函数 + 新开关 `privacy.related_from_vault`** | 满足 Q2（未判定路径与 `v0.8.1` 逐字节一致）；开关独立，回滚不影响 G6 clearance 过滤 | 未判定路径保留 traceback / `ALTER TABLE` / 派生库标题 / `NaN`（已知问题） | **选用** |
| B. 三条路径全部改为读 vault 与只读 | 一次修完所有路径 | 违反 Q2 硬口径（未判定路径必须与 `v0.8.1` 逐字节一致） | 否决 |
| C. 复用 `privacy.related_clearance` | 少一个配置键 | 回滚本修复会连带关掉 G6 的 CLI clearance 过滤 | 否决 |
| D. 派生库保留标题，读取时比对 hash | 新鲜时少读一次 | 判定路径为可见性判定已调用 `repository.get` 读取邻居，不省 I/O 且多分支 | 否决 |

### 2.1 入口分流与开关 `privacy.related_from_vault`
- **CLI**：仅修改 `_cleared_memory_related`（`cli.py:1845`）。`memory_related` 命令本体（`cli.py:1806-1842`）与 `related_clearance: false` 回落分支保持零改动。
  - 在 `_cleared_memory_related` 内仅调用一次 `_repo(root).read_config()`，先判 `related_clearance_enabled(config)`；仅当其为 `True` 时再判 `related_from_vault_enabled(config)`。`related_from_vault` 为 `False` 时走 `v0.8.2` 原路径（调用 `RelatedIndex.related(..., limit=sys.maxsize, tenant=runtime.tenant)`）。
- **MCP（原生与 Fleet）**：修改 `related_memories`（`runtime/memories.py`）。Fleet MCP 经 `server.py:269-278` 复用 `Gateway._handlers()["memory_related"]` -> `Runtime.related` -> `related_memories`，无需改动 `fleet_compat.py`。
  - `related_memories` 每次请求通过 `read_vault_yaml(repository.root).checked_config()` 读取当前 `vault.yaml` 的 `privacy.related_from_vault`（缺键、`None`、`privacy` 非映射按开；非 `bool` 抛 `RelatedSwitchError("config_error")`）。为 `False` 时走 `v0.8.2` 原路径（`RelatedIndex.related(..., limit=50, tenant=tenant)` + `visible_related_rows`）。
- 取值规则与 `related_clearance_enabled` 完全一致（YAML 1.1 `yes`/`no`/`on`/`off` 经 `yaml.safe_load` 为 `bool`；`"false"`、`0`、`null` 等非 `bool` 一律报 `config_error`）。

### 2.2 新增只读分批读取函数（`src/memfw/related.py`）
在 `RelatedIndex.related()` 与 `__all__` 之后追加只读读取能力（原 `RelatedIndex.related()` 与 `build_semantic()` 零改动）：
- **只读连接**：若派生库路径不存在，直接空返回（与 `v0.8.2` 一致）。否则使用 `Path(os.path.abspath(path)).as_uri() + "?mode=ro"` 以 `sqlite3.connect(..., uri=True)` 只读打开，正确转义 `?`、`#`、`%`、空格及非 ASCII 路径；不写任何 `-wal`/`-shm`/`-journal`。
- **缺失列兼容（无 `ALTER TABLE`）**：`PRAGMA table_info(related_items)` 查询列集合；若表不存在（空集合）则报错；若缺 `tenant` 或 `scope` 列，则在 SQL 过滤条件中对存在的 `related_items` 行（`i.id IS NOT NULL`）按 `''` 匹配，不执行任何写语句。
- **主体 tenant 校验与全量语义指纹校验（Q1）**：
  - `tenant is not None` 时先查主体在 `related_items` 中的 `tenant`（缺列按 `''`），不匹配或主体不存在直接返回空。
  - 当 `MEMFW_CATALOG_EMBEDDER_RELATED == "1"` 时，在产出任何批次之前，先查询主体全部符合 `tenant`/`scope` 过滤条件的 `method='semantic'` 边（outgoing UNION ALL incoming），交由 `_check_semantic_evidence` 校验；不符时直接抛出 `EmbedderMismatchError`（CLI 映射为 `related_unavailable`，MCP 原样输出 `embedder_mismatch`），不会因分批提前停止而漏检 `limit` 之外的语义边。
- **确定性分批与排序**：
  - 先用一条按 `(other_source, other_id)` 分组的聚合查询按 `(-MAX(0.0, MAX(score)), other_source, other_id)` 升序排出候选邻居键列表（若某组的聚合结果非有限数值或非数字，直接报畸形行）。
  - 按批大小（默认 `64`，若调用方指定 `max_neighbors` 如 MCP 的 `50` 则按窗口截断）分批拉取该批邻居键的 outgoing 与 incoming 边：
    - outgoing：`ORDER BY e.dst_source, e.dst_id, e.method`
    - incoming：`ORDER BY e.src_source, e.src_id, e.method`
  - 对批内**每一条边**及其关联的 `related_items.title`、`related_items.path` 在交给调用方做可见性过滤之前完成严格校验：
    - `title`、`path` 必须为 `str | None`（否则报畸形行，确保被 clearance 扣下的邻居若字段为 BLOB 同样失败关闭）；
    - `score` 必须为非 `bool` 的 `int | float` 且 `math.isfinite(score)`；
    - `evidence` 必须为合法 JSON 对象（`dict`），且递归检查其内部所有 `float` 值均满足 `math.isfinite`（同时 `json.loads(..., parse_constant=...)` 拒绝 `NaN`/`Infinity`/`-Infinity`）。
  - 批内合并同一邻居：先追加 outgoing（已按 `method` 二进制升序），再追加 incoming（已按 `method` 二进制升序）；`methods` 按同顺序去重；邻居最终 `score = max(0.0, max_edge_score)`；输出字典**不含** `title`/`path`。

### 2.3 标题与路径回填（调用方 `runtime/memories.py` & `cli.py`）
- 新增 `visible_related_rows_from_vault`（保持原有 `visible_related_rows` 签名与行为不变）。
- 仅保留 `source == "memory"` 且在当前 `repository.get(id)` 存在并通过 `visible(neighbour)` 判定的行；用同一 `MemoryDocument` 对象填入：
  - `"title": neighbour.title`
  - `"path": f"memories/{neighbour.id}.md"`
- 逐批判定，收够 `limit` 个可见邻居即停止向后拉取批次。
- CLI `--limit <= 0` 时：仍打开派生库、执行主体 tenant 校验、语义指纹校验及首批次畸形校验（确保损坏/被锁/缺表/畸形 DB 在 `--limit 0` 下同样报 `related_unavailable`），然后返回空列表 `[]`。
- MCP（Q2）：保留 `bounded = max(1, min(limit, 50))` 与 50 行预取窗口（`max_neighbors=50`），收够 `bounded` 个可见邻居或已检查满 50 个候选邻居即停。

---

## 3. 数据流与状态位置（五问之 3：请求和数据经过哪些步骤？状态保存在哪里？）

- **权威状态（Truth）**：vault Markdown 文件（`memories/<id>.md` 的 `title`、`privacy`、`tenant`、`source`）与 `vault.yaml`（`privacy.related_clearance`、`privacy.related_from_vault`）。
- **派生状态（Derived，只读）**：`.memfw-related.sqlite`（或 CLI `--related-db` 指定的路径）中的 `related_items` 与 `related_edges`。判定路径仅以 `mode=ro` 读取邻接边、`method`、`score`、`evidence` 及类型校验所需的 `title`/`path` 原始列值，绝不写库、不创建 `-wal`/`-shm`/`-journal`。
- **请求流**：
  1. CLI `_cleared_memory_related` / MCP `related_memories` 读取 `vault.yaml` 开关；
  2. 若 `related_from_vault` 为 `False`，转入 `v0.8.2` `RelatedIndex.related()` + `visible_related_rows`；
  3. 若为 `True`，先验证主体记忆存在且可见（CLI 对非法 id 转义回显 `Memory not found`，被扣/不存在均统一为 `Memory not found: <id>`）；
  4. 以 `mode=ro` 打开派生库 → tenant 校验 → 全量语义指纹校验（仅在 `MEMFW_CATALOG_EMBEDDER_RELATED=1` 时） → 按 `(-score, source, id)` 排出邻居键并分批查询边 + 逐行校验 → 调用方通过 `visible_related_rows_from_vault` 判定可见性并回填 `doc.title` 与 `f"memories/{doc.id}.md"` → 凑满 `limit`（MCP 上限 50 窗口）即停；
  5. 序列化输出 RFC 8259 JSON（`allow_nan=False`）。

---

## 4. 失败模式、发现与恢复（五问之 4：哪些地方可能失败？如何发现、恢复或停止？）

| 失败场景 | 处理与输出（CLI 判定路径 / 原生 & Fleet MCP） | 发现方式与恢复 |
|---|---|---|
| 派生库不存在 | 空列表 `[]`（与 `v0.8.2` 一致） | 正常返回 |
| 非 SQLite、缺表（`related_items`/`related_edges`）、文件被锁、只读打开失败 | CLI：`error: related_unavailable`，rc 2，stdout 空；MCP：工具错误文本 `related_unavailable` | 单测与三入口回归测试；释放锁或重建派生库恢复 |
| 行畸形（`title`/`path` 为 BLOB/非文本、非有限 `score`、`evidence` 非 JSON 对象或含 `NaN`/`±Infinity`） | 同上（`related_unavailable`） | 单测验证，重跑 `memfw memory-related-build` 恢复 |
| `MEMFW_CATALOG_EMBEDDER_RELATED=1` 语义指纹不符（含 `limit` 之外的语义边） | CLI：`error: related_unavailable`，rc 2；MCP：工具错误文本 `embedder_mismatch`（Q1） | 单测覆盖；重建语义索引或对齐 embedder |
| `privacy.related_from_vault` 非布尔 | CLI：`error: config_error`，rc 2；MCP：工具错误文本 `config_error` | 修正 `vault.yaml` 为 YAML 布尔值 |
| 回滚需求 | 在 `vault.yaml` 设置 `privacy: {related_from_vault: false}` | 下一次 CLI 启动或下一次 MCP `tools/call` 即刻生效（无需重启 MCP 进程） |

---

## 5. 验证计划（五问之 5：用什么测试验证？能证明什么，还有什么没验证？）

- **原触发回归（`tests/test_related_staleness_*.py`，py3.14 & py3.11，Canon TDD 红→绿）**：覆盖 OpenSpec 草稿全部 24 个场景及 Q1/Q2 补充场景（`limit` 外语义边指纹校验、MCP 50 行窗口），以及 2,000 邻居 `load_sensitive` 计时（记录 `load1`）。
- **两套关闭态逐字节比对**：
  - `privacy.related_from_vault: false` across CLI / 原生 MCP / Fleet MCP vs `v0.8.2` (`4438e615`)（含派生库运行后 sha256）；
  - 未设 `MEMFW_MCP_CLEARANCE`（未设/空串/纯空白）与 `privacy.related_clearance: false` vs `v0.8.1` (`c2dfd5b3`)（按 M-9 规范化 traceback 行号与安装路径前缀）。
- **回归与套件**：G6 验收套件（`refs/suites/g6-r3`，py3.14 & py3.11）、`tests/acceptance/recall_060/`、`tests/acceptance/delete_cascade/`、`ruff check .`、`ruff format --check`、`mypy`、py3.14 全量 `full-run.py`。
- **边界**：`memfw notes related`、只读 HTTP `/related`、`RelatedIndex.build_semantic` 与未设 clearance 路径均不在本 change 范围内。

---

## 6. 与其他 change 的关系

- 合入顺序：`v0.8.2` → `sliceA-r8` → **本 change (`agy-g6f`)** → `g3f` → `delerr` → `g5f` → 风险矩阵。
- `agy-083-semvec` 修改 `RelatedIndex.build_semantic`，排在本 change 之后；本 change 保持 `build_semantic()` 与 `related()` 零 diff。

---

## 7. 已知问题（合入后仍在）

- CLI 未设 clearance 或 `privacy.related_clearance: false` 的未判定路径（按 Q2 保持与 `v0.8.1` 逐字节一致）：派生库损坏/被锁仍输出 rc 1 与带路径的 traceback（行号随 `cli.py` 移动）；仍读取派生库旧标题/路径；读旧 schema 仍执行 `ALTER TABLE`；`evidence` 仍无 `ORDER BY`；`NaN`/`±Infinity` 仍原样输出。
- 派生库被另一进程持有独占锁时，三个入口均在默认 SQLite 锁等待（连同 CLI 启动约 8–9 s）后报错。

---

## 8. 偏离与 D1 实测结论

### D1 实测结论（基于 `STAGING_BASE` `d1d53cbb` 与 `v0.8.2` `4438e615`）

1. **`memory-related-build` 写 `title`/`path` 的取法与行号**：
   - 〔事实〕`RelatedIndex.rebuild_memory`（`src/memfw/related.py:470-481`，`v0.8.2` 与 `STAGING_BASE` 行号一致）写入 `RelatedItem("memory", doc.id, doc.title, f"memories/{doc.id}.md", ...)`。
   - 调用方 `visible_related_rows_from_vault` 直接使用 `repository.get(id)` 返回的同一个 `MemoryDocument` 对象，填入 `"title": neighbour.title` 与 `"path": f"memories/{neighbour.id}.md"`，与 build 形态完全一致。
2. **`mcp/protocol.py` 对 `MemfwError` 子类的输出文本（Re-plan 核验）**：
   - 〔事实〕`src/memfw/mcp/protocol.py:59-81` 的 `_exception_message(exc, root)` 对 `RelatedUnavailableError(MemfwError)`（消息为 `"related_unavailable"`）不命中 `VaultYamlReadError`、`RecallAdapterError`、`sqlite3.Error`、`_INTERNAL_ERROR_PATTERN`（`:22-29`）和 `_ABSOLUTE_PATH`（`:84`），直接经 `_client_message`（`:32-56`）原样返回 `"related_unavailable"`。无需修改 `protocol.py`。
   - 〔边界注记〕`_client_message` 会替换 `str(root)`，生产环境 `root` 为真实目录路径（不等于 `"related_unavailable"`）；同时 `RelatedUnavailableError` 在 `runtime/memories.py` 定义（不改 `core/errors.py`）。
3. **MCP 读取 `privacy.related_from_vault` 的时机**：
   - 〔事实〕`Runtime.related`（`src/memfw/runtime/runtime.py:1570-1587`）每次调用 `related_memories(self.root, repository, ...)`。在 `related_memories` 入口直接调用 `read_vault_yaml(repository.root).checked_config()` 并校验 `related_from_vault_enabled(config)`，使得长驻 MCP 进程下修改 `vault.yaml` 在**下一次** `tools/call` 立即生效；且当 `vault.yaml` 不存在或为空文档（`config is None`）时按默认值 `True` 放行，无效 YAML 抛 `VaultYamlReadError`（MCP 映射为 `config_error`）。
   - 为保持 CLI 在非 vault 目录下的 G6 `vault_unavailable` 行为不变，CLI `_cleared_memory_related` 仍调用一次 `_repo(root).read_config()`，从中依次读取 `related_clearance_enabled` 与 `related_from_vault_enabled`。
4. **分批读取与排序做法**：
   - 先用 SQL 聚合查询按 `(-MAX(0.0, MAX(score)), other_source, other_id)` 升序获取候选邻居键（含 outgoing 与 incoming 合并后的最大分数），再按批拉取明细边（outgoing 按 `e.dst_source, e.dst_id, e.method`，incoming 按 `e.src_source, e.src_id, e.method` 排序）并在每批内部先完成全行合法性校验（`title`/`path`、有限 `score`、合法 JSON 对象与有限 `evidence` 数值），再交由调用方按可见性过滤与计数截断。
5. **QUESTION 1–4 落实**（按 2026-12-13 Waived Rulings 执行）：
   - **Q1**：`MEMFW_CATALOG_EMBEDDER_RELATED=1` 时，分批前先查询主体所有符合 `tenant`/`scope` 过滤的 `method='semantic'` 边并调用 `_check_semantic_evidence`；错误文本保持 `v0.8.2`（CLI `related_unavailable`，MCP `embedder_mismatch`）。
   - **Q2**：MCP 保留 `50` 行预取窗口（收够 `bounded` 个可见邻居或检查满 50 个候选邻居即停）；CLI 分批按 `limit` 个可见邻居停止，取消 `sys.maxsize` 全量拉取。
   - **Q3**：开发测试「改标题未重建」场景使用不含旧标题子串的新标题 `"合成标题丁"` 替代 `"合成标题乙二"`，以无歧义验证旧标题不再出现。
   - **Q4**：直接修改派生库的单测（乱序 evidence、非对象 evidence、`NaN`/`±Infinity`、缺失 `related_edges` 表、BLOB 列等）均在测试 docstring/注释中显式记录列名与表结构依赖。

### 相对 OpenSpec 草稿的偏离

- **偏离 1（Q1 补充）**：OpenSpec 草稿未显式提及 `_check_semantic_evidence` 的全量校验范围；本实现按 Q1 在分批之前先全量校验主体语义边指纹，防止 `limit` 之外的不符语义边漏检。
- **偏离 2（Q2 澄清）**：草稿 `specs/privacy/spec.md`「判定路径邻居读取有上限」要求结果等价于读取全部邻居再取前 `limit` 个；按 Q2，该全量等价约束仅适用于 CLI，MCP 保持 50 行预取窗口（`CHANGELOG` 已有已知边界与 `docs/cli-mcp-parity.md` 一致）。
- **偏离 3（Q3 文本）**：草稿「改标题未重建」场景字面新标题 `"合成标题乙二"` 包含旧标题 `"合成标题乙"`；开发侧回归测试使用 `"合成标题丁"` 以避免子串自相矛盾。
- **偏离 4（D0 行号）**：`sliceA-r8` 合入 `STAGING_BASE` 后，`cli.py` 与 `runtime/memories.py` 存在行号偏移（`cli.py: memory_related` `1635→1806`，`_cleared_memory_related` `1674→1845`；`memories.py: related_memories` `229→239`），`related.py` 行号未变。
- **偏离 5（`CHANGELOG.md` 归属）**：草稿 `tasks.md` D7 要求改 `CHANGELOG.md`；按卡片规则，本卡不修改 `CHANGELOG.md`，而是在交付报告中提供 `CHANGELOG 草稿`（含 `NaN` 已知问题在 `v0.8.2` 已存在、改为限定未设 clearance 路径的说明）由集成方落盘。

# design: add-graph-health-report

> 基于 `v0.8.0` (`9f8ecc9397ae4bfaffed42f408a195ccf5f75eff`) 源码核实补全。与规划草稿的差异全部记入文末「偏离」一节。

## 0. 现状（v0.8.0 `9f8ecc93` 事实核实）

- **`related` 投影**（`src/memfw/related.py`）：
  - SQLite 路径由 `--related-db` 决定，默认 `Path(".memfw-related.sqlite")`（相对当前工作目录，与 `memory-related-build` `cli.py:1540`、`memory-related` `cli.py:1582` 一致）。
  - 表结构（`related.py:163-176`）：
    - `related_items(source, id, title, path, hash, text, tenant, scope)`，`PRIMARY KEY (source, id)`；
    - `related_edges(src_source, src_id, dst_source, dst_id, method, score, evidence)`，`PRIMARY KEY (src_source, src_id, dst_source, dst_id, method)`。
  - **记忆来源名（D1 确认）**：`"memory"`（`related.py:472, 496, 505, 514, 523, 531`）；非记忆来源为 `"notes"` 与 `"notes_sections"`，概念不在 `related` 中索引。
  - **`related` 哈希口径（D1 确认）**：`rebuild_memory`（`related.py:465-479`）过滤 `doc.valid_to is None`（包含所有租户及 stub），以 `str(doc.updated_at)` 写入 `related_items.hash`（`related.py:476`），并非文件内容 SHA-256。无 `meta` 表与构建时间戳。
  - **禁止复用 `RelatedIndex`**（`related.py:157-178, 661-669`）：`_connect()` 会建目录并 `CREATE TABLE`，`related()` 会执行 `ALTER TABLE` 迁移。

- **类型化边投影**（`src/memfw/edges.py`、`src/memfw/core/local_data.py`）：
  - 路径由 `edges.projection_path(root)` 计算：`<Path.home()>/.local/share/memfw/edges/<sha256(str(Path(root).expanduser().resolve()))[:24]>.sqlite3`（`local_data.py:67-90`、`edges.py:138, 150-153`）。
  - 表结构（`edges.py:135, 425-449, 568-581`）：`SCHEMA_VERSION = 2`，建库时 `PRAGMA journal_mode = DELETE`。
    - `meta(key, value)`：含 `schema_version` (`"2"`)、`version` (`edge_set_version(rows)`，前缀 `"edges-v1:"`)、以及 vault 身份键 `vault_path` / `vault_id` / `vault_genesis`。
    - `edges(relation, source, target, source_kind, target_kind, field, source_tenant, target_tenant, source_privacy, target_privacy, valid_from, valid_to, epistemic_max)`。
  - 记忆节点类型：`source_kind = "memory"` 且 `target_kind = "memory"`（`ports/projection_store.py:55-63`、`edges.py:254, 319`）。
  - **禁止复用 `SqliteProjectionStore._connect()`**（`edges.py:487-497`）：其仅用 `?mode=ro`，遇到 WAL 时可能创建 `-shm`。

- **`collect_edges(repo)` 只读核实（D1 确认）**：
  - 逐行审计 `edges.collect_edges(repository)`（`edges.py:211-420`）：仅调用 `builtin_relation_table()`、`repository.read_config()`、`load_concepts(repository.root)`、`repository.list()`（不加 `@_serialized`、不触碰 `.memfw.lock`）与 `_frontmatter(...)`，**100% 只读，不写 vault、不建锁文件、不建任何目录或附属文件**。
  - 注意：`edges.rebuild()` 经由 `local_data.read_vault()` 会先尝试 `host._locked()` 创建 `.memfw.lock`；因此图健康命令不得调用 `read_vault()`，须直接只读调用 `repository.list()`、`vault_identity(repository)` 与 `collect_edges(repository)`。

- **调用范围与隐私判定复用点（D1 确认）**：
  - 与 `memfw search` 完全一致（`cli.py:4022-4040` → `runtime/settings.py:61-111`）：
    - `tenant = settings.tenant`（来自 `MEMFW_TENANT`，缺省 `""`，不做 `.strip()`，精确相等匹配 `doc.tenant == tenant`）；
    - `clearance = settings.clearance`（经 `memfw.ports.privacy.parse_clearance(os.environ.get("MEMFW_MCP_CLEARANCE"))`：未设/空串/纯空白 → `None` 不过滤；格式错误或含未知等级如 `fleet` → 收窄为 `MALFORMED_CLEARANCE = frozenset({"public"})`）。
  - 隐私判定唯一复用点：`memfw.core.catalog_admit.admit_document_privacy(doc, clearance=clearance, legacy_privacy=legacy_default)`（其中 `legacy_default = repository.legacy_privacy_default()`），底层统一经 `effective_level` 与 `memfw_catalog_contract.admit` 裁决：
    - `privacy` 缺省/`null` 按 `legacy_default`（默认 `"local-private"`）；
    - `privacy` 为 `""`、`"   "`、非字符串（模型已转字符串）、未知值 → `"unknown"`（配置任何 clearance 时均 fail-closed 拒绝）；
    - 大小写变体（`PUBLIC`、`Shared`）与 `fleet` 别名（映射为 `shared`）均正确归并；
    - 顶层 `sensitivity` 与 `privacy:`/`sensitivity:` 标签均取最严格值。
  - 节点定义：只读扫描 `memories/*.md`（经 `repository.list()`，损坏文件与无效 `tenant` 如 `null`/非字符串自动跳过 fail-closed），过滤 `not doc.is_stub`、`doc.tenant == tenant` 且 `admit_document_privacy(...)` 为真。

## 1. 模块布局与计算接口

- **包路径**：`src/memfw/graph_health/`（在 `tests/architecture/layers.py` 中注册为 `L3-capability`，可导入 `L0-ports` / `L2-vault` / `L1-projection`，严禁被 `memfw.recall` 导入，不向上导入 `L4-runtime` / `L5-interface`）：
  1. `src/memfw/graph_health/metrics.py`（D2，纯计算，零 `sqlite3`、零文件系统 I/O）：
     - 常量：`SCHEMA = "memfw-graph-health/1"`、`DEGREE_BINS = ("0", "1", "2", "3-4", "5-8", "9-16", "17-32", "33+")`、`OBSERVATIONAL_NOTE = "observation only, not an optimization target"`、`NONE_TYPE = "(none)"`。
     - 数据模型：`MemoryNode(id: str, memory_type: str | None)`、`ProjectionStatus(status: Literal["ok", "stale", "unavailable"], projected_at: str | None, reason: str | None)`。
     - 纯函数：
       - `nearest_rank_percentile(sorted_values, q)`：最近秩法 `sorted_values[math.ceil(q * n) - 1]`（`n == 0` 返回 `None`）。
       - `degree_histogram(values)`：8 个固定分箱全出现。
       - `degree_summary(values)`：`{"p50", "p90", "p99", "max", "histogram"}`。
       - `connected_components(node_ids, directed_edges)`：并查集算无向弱连通，孤立节点各计 1 个分量；`n == 0` 时 `count=0, largest=0, largest_ratio=None`。
       - `compute_type_coverage(nodes, degree_by_id)`：缺失 `type` 写作 `"(none)"`（`(none)` 只指缺失 type；空串、空白和 JSON null 各自成行），按 `type` 升序；`ratio` 保留 6 位小数。
       - `compute_observational(total_degrees)`：基于 `graphs.merged` 的总度 `in + out` 分布；`n == 0` 返回 `None`；不同总度值个数 `K <= 1` 时 `I = 0.0`、`complexity = 0.0`；否则用**未四舍五入的 `I = H / ln(K)`** 计算 `4 * I * (1 - I)`，输出时两者均保留 4 位小数（与 spec 已知答案 `0.9206` / `0.2923` 精确吻合）。
       - `compute_graph_metrics(nodes, edges, *, top=10)`：过滤端点不在可见节点集合内的边与自环 `src == dst`，对 `(src, dst)` 去重后汇总所有指标；`top_in_degree` 仅列入度 `>= 1`，按 `(-in_degree, id)` 排序取前 `top`。
       - `build_health_report(...) -> tuple[int, dict[str, Any]]`：两份投影均不可用时返回 `(4, {"status": "unavailable", "reason": "graph_projections_missing" | "graph_projections_unreadable"})`；至少一份可用时返回 `(0, payload)`，其中 `graphs.merged` 对可用投影的有向边取并集。
  2. `src/memfw/graph_health/projections.py`（D3，严格只读 I/O）：
     - 只读打开 SQLite：拒绝符号链接与非普通文件。`graph_health/_sqlite_snapshot.open_sqlite_snapshot` 把主文件和已提交的 WAL 读进内存再反序列化，连接上设置 `PRAGMA query_only=ON`。不使用 `?mode=ro&immutable=1` 打开投影文件（见「偏离」1）。
     - `load_related_projection(...)`：检查文件存在性（不存在 → `related_projection_missing`）、只读打开并验证 `related_items` / `related_edges` 表及所需列可读（失败 → `related_projection_unreadable`）、读取 `source = 'memory'` 的 `(id, hash)` 集合与 `src_source = 'memory' AND dst_source = 'memory'` 的边集合。
     - `load_typed_projection(...)`：检查 `edges.projection_path(root)` 存在性（不存在 → `typed_projection_missing`）、只读打开并验证 `meta` / `edges` 表、`schema_version == "2"` 且身份键齐全（失败 → `typed_projection_unreadable`）。身份键齐全但 `vault_identity(repo).mismatch(meta)` 不是 `None` 时状态是 `stale` 并丢弃旧边。读取 `source_kind = 'memory' AND target_kind = 'memory'` 的 `(source, target)` 边集合。
     - `run_graph_health(repository, *, tenant, clearance, related_db, top=10, home=None) -> tuple[int, dict[str, Any]]`。
  3. `src/memfw/cli.py`（D4）：
     - 在 `graph_app` 下新增 `@graph_app.command("health")`：
       - `--json`（`bool = True`，接受 `--json` 或默认输出单行 JSON，与 `projection export`/`resolve` 一致）；
       - `--root` / `-r`（`Path = Path(".")`）；
       - `--related-db`（`Path = Path(".memfw-related.sqlite")`）；
       - `--top`（`int = 10`，`min=1, max=100`，越界由 Typer 返回退出码 2）。
     - 通过 `resolve_settings()` 获取与 `memfw search` 相同的 `tenant` 与 `clearance`。
     - 退出码：至少一份投影可用为 `0`；两份均不可用为 `4`，stdout 仅输出 `{"status": "unavailable", "reason": "..."}`，stderr 不输出路径或 SQLite 异常原文。

## 2. stale 判定

- **`related` 投影**：
  - 投影中读取 `SELECT id, hash FROM related_items WHERE source = 'memory'` 得到集合 `P`。
  - 当前 vault 只读计算 `V = {(doc.id, str(doc.updated_at)) for doc in all_docs if doc.valid_to is None}`（与 `related.py:465-476` 完全同口径）。
  - `P != V` → `stale`，否则 `ok`。
- **类型化边投影**：
  - 内存只读调用 `edge_set_version(collect_edges(repository))` 与 `meta["version"]` 比对；不一致 → `stale`。
  - 同时比对 `memories/` 目录及各 `memories/*.md` 的最新 `st_mtime_ns` 与投影文件 `st_mtime_ns`：若 `latest_memory_mtime_ns > typed_mtime_ns`，即便新增/编辑的是零边孤立记忆，也判为 `stale`（见「偏离」2）。
- **`projected_at`**：
  - `status` 为 `"ok"` 或 `"stale"` 时，取投影文件 `stat().st_mtime` 格式化为 UTC ISO-8601（`Z` 后缀）。
  - `status` 为 `"unavailable"` 时恒为 `null`。

## 3. 宪章 §2 逐条核对

1. **默认不变**：新子命令 `memfw graph health`，无配置开关，不调用时已有命令行为、输出、文件与 `v0.8.0` 逐字节一致。已批准的两项例外（R5）：`graph --help` 多出一行 `health`；解释器字节码缓存。
2. **写入边界**：不写 vault，不触碰 `.memfw.lock`，不在 vault、投影目录或其他位置新建任何文件（含 `-wal`/`-shm`/`-journal`）。
3. **分层**：`memfw.graph_health` 注册为 `L3-capability`，仅向下依赖 `L0-ports`/`L2`/`L1`，不被召回路径导入；CLI 译码在 `L5-interface`（`cli.py`）。
4. **范围**：一个包、一个 PR，仅新增 `graph_health`、CLI 子命令、测试与文档。
5. **依赖**：零新增第三方依赖（不引入图库），仅使用 Python 标准库与现有 `memfw` 内部契约。
6. **错误脱敏**：所有输出（含 stderr）仅包含 id、type 值、固定错误码与数值，绝不含正文、标题、文件路径或 SQLite 报错原文。
7. **隐私与租户**：复用 `resolve_settings()` + `admit_document_privacy()`，不在本模块重造第二套隐私判定。
8. **可回滚**：纯增量只读能力，删除命令与模块即可无副作用回滚。
9. **派生物定位**：投影仅作只读派生物，缺失/损坏时返回固定状态码，绝不自动重建。
10. **无副作用**：同第 2 条。
11. **测试与文档**：按 tasks D1–D6 逐项提交、先红后绿，并补齐文档与 `CHANGELOG.md`。

## 4. 失败处理

- 单份投影缺失 → `unavailable` + `related_projection_missing` / `typed_projection_missing`，`projected_at: null`，`graphs.<name>: null`，另一份照常计算并作为 `graphs.merged`，退出码 `0`。
- 单份投影损坏 / 符号链接 / 缺表 / `schema_version` 不符 → `unavailable` + `*_projection_unreadable`，`projected_at: null`，stderr 静默（不泄露路径与 SQLite 细节），退出码取决于另一份是否可用。vault 身份不匹配 → `stale`，不是 `*_projection_unreadable`。
- 两份投影均不可用 → 若两份均缺失返回 `{"status": "unavailable", "reason": "graph_projections_missing"}`，其余情况返回 `{"status": "unavailable", "reason": "graph_projections_unreadable"}`，退出码 `4`。
- `collect_edges` 因本体概念文件损坏抛出 `OntologyError` → 无法确认类型化边投影是否一致时，保守将 `typed` 标为 `stale`（仍输出基于投影的指标，不泄露路径）。

## 偏离

1. **已有 `-wal` 附属文件时的 SQLite 只读打开方式与防 TOCTOU（较草稿 §0 严格加固）**：
   - 草稿假设直接调用 `history/sources/base.py:open_sqlite_readonly` 即可避免生成 `-shm`。实测 `v0.8.0`（SQLite 3.54.1）发现：`open_sqlite_readonly` 在目录已存在 `-wal` 时会退回裸 `?mode=ro`（去掉 `immutable=1`），从而在投影目录中新建 `<db>-shm`，且在“先查有无 sidecar 再调用 `open_sqlite_readonly`”之间仍存在竞态窗口。
   - **现行读法**（r2 起，取代上面这条已被否定的 `immutable=1` 打开）：`graph_health/_sqlite_snapshot.open_sqlite_snapshot` 用 `lstat` 拒绝符号链接和非普通文件，用 `os.open(..., O_RDONLY | O_NOFOLLOW | O_NONBLOCK)` 读入主文件字节，再把已提交的 WAL 帧应用到内存映像并反序列化，连接上设置 `PRAGMA query_only=ON`。不调用 `open_sqlite_readonly`，也不以 `?mode=ro&immutable=1` 打开投影，因此不新建 `-shm`。两个写入端仍用 `DELETE` 日志模式；外部工具留下的已提交 WAL 也会进入快照，所以主文件并不总是完整投影。读的过程中主文件、WAL 或 journal 的 `(st_dev, st_ino, st_size, st_mtime_ns, st_ctime_ns)` 有变化就整次重读，最多 `_SNAPSHOT_ATTEMPTS = 5` 次；五次都不稳定则快照不可用（投影记 `*_projection_unreadable`）。WAL 页大小与主库不一致时同样不可用。未提交的 WAL 帧不进入快照。
2. **类型化边投影 `stale` 判定补充 `memories/` mtime 检查与已知边界（较草稿 §2 补充）**：
   - 草稿仅以 `edge_set_version(collect_edges(repo)) != meta["version"]` 判 `stale`。但在 spec「Scenario: 过期」中，构建投影后若新增一条**无任何边**的孤立记忆，`collect_edges(repo)` 返回的边集合完全不变，`edge_set_version` 仍等于 `meta["version"]`，会误判为 `ok`。
   - **保守做法**：`typed` 投影的 `stale` 条件取 `version_changed OR latest_memories_mtime_ns > typed_mtime_ns`（仅检查 `memories/` 目录及 `memories/*.md` 的 `st_mtime_ns`，不检查 `events.jsonl` 以免 `memfw search` 等操作误报）。已知边界：(a) 在粗粒度文件系统时钟同一 tick 内追加零边孤立记忆可能无法通过 mtime 区分；(b) 空库（0 事件且无 `vault_id`）建 `typed` 后再写首条记忆时，身份对不上，状态是 `stale`（丢掉旧边，`projected_at` 仍取投影文件 mtime），不是 `typed_projection_unreadable`（见「偏离」4）；(c) `related` 投影按 `related_items.hash = str(doc.updated_at)` 比对，手工改文件正文但未改 `updated_at` 时不会触发 `stale`。
3. **两份投影均不可用时的 JSON 键集**：
   - spec 第 77、88 行明确要求两份投影均不可用时 stdout **正好**为 `{"status": "unavailable", "reason": "graph_projections_missing"}`（或 `graph_projections_unreadable`），不含 `schema` 键（不同于 `handoff --format json` 额外带 `schema`）。实现严格遵守 spec 精确双键格式。
4. **mtime 近似，以及 related 投影没有 vault 身份（R3，不改行为）**：
   - typed 投影的 mtime 检查是近似。孤立记忆发生了变化，但 `memories/` 目录和 `memories/*.md` 的时间戳没有超过投影文件的时间戳，并且边版本与 vault 身份都不变时，typed 状态仍可能是 `ok`。报告仍然按当前可见节点计数。粗粒度文件系统在同一时刻追加一条零边孤立记忆，就落在这个局限里。
   - related 投影只保存记忆 id 和修订哈希，没有 vault 身份。同一路径换成另一个库，而相关记忆的 `updated_at` 又相同的时候，related 可以报 `ok`，并把旧边里仍然存在的 id 算进去。typed 在身份不符时报告 `stale` 并丢掉旧边。维持现状：换库时不要沿用旧的 related 文件。要不要以后给 related 加身份，另立一项。

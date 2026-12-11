# design: unify-sqlite-snapshot

> 基于 `v0.8.2` (`4438e615a4101b458a3a5213ad396710e2806d48`) 源码核实与探针基线编写。

## 1. 五问设计说明

### 1.1 要解决什么问题？不改会怎样？
1. 〔事实〕`v0.8.2` 仓库内存在两份几乎同构的只读 SQLite 快照模块：`src/memfw/core/sqlite_snapshot.py`（283 行，WG 锚定模式调用）与 `src/memfw/graph_health/_sqlite_snapshot.py`（343 行，graph health 非锚定模式调用）。
2. 〔事实〕`core.sqlite_snapshot` 的非锚定分支缺少 `graph_health/_sqlite_snapshot.py` 的 N1–N3 保护：不做 `F_GETLK`/`F_OFD_GETLK` 写锁探测（S3 MEMORY/OFF 读到未提交溢出页）、不先检验 WAL 页大小（S4d 页大小不同却含未提交帧时照常打开）、主库为回滚模式且旁边有已提交 WAL 时不报错而是静默返回旧主库（S4a/S4c）。
3. 〔事实〕`working/store.py:1094` 调用 `open_sqlite_snapshot(..., dir_fd=dir_fd, expected_id=...)` 时子进程固定 `timeout=5.0`，忽略调用方的 `_connect_timeout()` 剩余预算；当剩余预算 ≤ 0 或仅剩 0.3s 时，仍会起子进程或最多阻塞 5 秒。
4. 不改的后果：同一概念存在两套实现和两套语义（违反「同一个概念只有一个名字」）；未来调用 `core.open_sqlite_snapshot(path)` 的新调用方（包括后续经验库合入时的 `capture/suggestions.py`）会踩中 N1/N2；WG 在快照路径上仍会超出调用方预算。

### 1.2 方案与取舍（含 Q1–Q4 裁定口径）
- **Q1（是否保留 `graph_health/_sqlite_snapshot.py` 转发壳）**：**删除** `src/memfw/graph_health/_sqlite_snapshot.py`，`src/memfw/graph_health/projections.py:18` 直接从 `memfw.core.sqlite_snapshot` 导入 `open_sqlite_snapshot`。原因是该模块以下划线开头且不在 `graph_health/__init__.py` 导出，留薄壳会保留第二个名字。
- **Q2（WG 快照超时语义）**：在 `memfw.core.sqlite_snapshot` 定义仅依赖标准库的 `class SqliteSnapshotTimeoutError(sqlite3.OperationalError)`；`open_sqlite_snapshot` 新增仅关键字参数 `timeout: float = 5.0`。当 `dir_fd` 锚定模式下 `timeout <= 0` 或 `subprocess.run(..., timeout=timeout)` 抛出 `subprocess.TimeoutExpired` 时，抛出 `SqliteSnapshotTimeoutError`；`working/store.py` `_read_connection()` 传 `timeout=_connect_timeout()`，并在 `except (sqlite3.Error, OSError)` 之前优先捕获 `SqliteSnapshotTimeoutError` 转为 `WorkingTimeoutError()`。这样预算用尽时与 `_dir_lock` / `_connect_timeout()` 保持完全一致的 `timeout` 槽与 `degraded: "working_timeout"` 语义，且其他调用方的 `timeout=5.0` 默认行为不变。
- **Q3（锚定模式是否加写锁探测）**：**不加**。锚定模式限定主库必须是 WAL（`\x02\x02`），N1/N2 在 WAL 主库不触发；POSIX 锁按进程计，且父进程在外部持有锁，子进程内测 `F_GETLK` 或在持 EXCLUSIVE 锁的已提交 WAL（S3x）上探测都会产生误拒。
- **Q4（延迟测试钩子）**：**不加**产品内 `MEMFW_TESTING` 子进程延迟钩子，截止路径由开发单测（mock `subprocess.run`）加审计变异证明。
- **文件元数据与重试兼容性**：`tests/test_graph_health_wal.py:286-356` 通过 `Path.lstat` monkeypatch 与 6 字段 `_FrozenStat`（不含 `st_uid`/`st_nlink`）测试非锚定重试路径；因此 `_file_state(path, dir_fd=None)` 保持 `path.lstat()` 与 `open(path, "rb", opener=_open_regular_file)`，`_file_version(..., anchored=False)` 保持 5 字段；`anchored=True`（`expected_id is not None`）保持 `os.stat(path, dir_fd=dir_fd, follow_symlinks=False)` 与 8 字段，并将 `ctypes`/`fcntl`/`errno` 延迟导入放在 `_sqlite_write_lock_held()` 内部（仅非锚定主文件探测路径触发），保证 `-I -B -S` 锚定子进程零额外模块导入开销。

### 1.3 请求、数据流与模块边界
```text
Non-anchored caller (graph_health/projections.py):
  open_sqlite_snapshot(path)
    -> _snapshot_bytes(path)
       -> _file_state(p, None) via Path.lstat() + _file_version(..., anchored=False) (5 fields)
       -> _read_verified_file(..., probe_write_lock=True) via opener=_open_regular_file + _sqlite_write_lock_held()
       -> rollback journal check + _valid_wal_header(wal) page-size & committed-frame guards + _apply_wal
       -> sqlite3.connect(":memory:").deserialize(data)

Anchored caller (working/store.py:_read_connection):
  open_sqlite_snapshot(Path(filename), dir_fd=dir_fd, expected_id=file_id, timeout=_connect_timeout())
    -> if timeout <= 0: raise SqliteSnapshotTimeoutError (no subprocess spawned)
    -> subprocess.run([sys.executable, "-I", "-B", "-S", __file__, ...], timeout=timeout)
       -> TimeoutExpired -> raise SqliteSnapshotTimeoutError -> WorkingTimeoutError
       -> child runs _snapshot_bytes(Path(name), dir_fd=fd, expected_id=...)
          (os.stat dir_fd nofollow, 8-field version, owner-private check, WAL \x02\x02, no lock probe)
```

### 1.4 可能失败点与恢复 / 止损
- 并发修改 / 持写锁：最多重试 `_SNAPSHOT_ATTEMPTS = 5` 次，仍冲突则抛 `sqlite3.OperationalError("database changed while being read")`，由 graph health 映射为 `*_projection_unreadable`、由 WG 映射为 `store_unavailable`。
- 快照子进程超出调用方剩余预算：`subprocess.run` 超时自动终止并回收子进程，抛出 `SqliteSnapshotTimeoutError` -> WG 上层返回 `WorkingTimeoutError`（`closing` 回落到 free 包）。
- 平台缺少 `O_NOFOLLOW`/`O_NONBLOCK` 或不支持 `sqlite3.Connection.deserialize`：明确抛出 `sqlite3.OperationalError`，不回退到不安全直接打开文件（不创建 `-wal`/`-shm` sidecar）。

### 1.5 偏离与遗留文档记录
- 无设计偏离。
- 遗留文档路径提示（按卡片要求本卡不越权修改，交付时写入报告）：
  - `openspec/changes/add-graph-health-report/design.md` 第 55、106 行仍引用旧路径 `graph_health/_sqlite_snapshot`。
  - `CHANGELOG.md` 第 624–635 行 M-8(a)(c) 与第 679–683 行双份实现说明由集成方按报告草稿同步更新。

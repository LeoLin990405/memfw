# fix-test-date-bombs design

## 1. 要解决什么问题？不改会怎样？

本 change 修复 `tests/` 下与墙上时钟（wall clock）耦合的测试缺陷（只改开发侧测试，不修改 `src/`、`packages/` 或已冻结的 `tests/acceptance/`）：

1. **r4 M-1（`tests/test_m9_write_gate_wiring.py` 自检盲区）**：`test_pinned_review_clock_drives_candidate_expiry` 目前只断言了 `list_batch_candidates` 和 CLI `candidates-review --action list` 两条列表路径，未覆盖审核路径 `batch_review_candidates`。`batch_review_candidates`（`src/memfw/meta/review_batch.py:1290`）在未传 `now` 时独立读取模块级 `datetime`，若误删 `_REVIEW_CLOCK_MODULES` 中的 `memfw.meta.review_batch`，TTL（2026-12-22T12:00Z）到期前 22 条用例全绿、到期前自检完全失灵。
2. **r4 M-2（`tests/test_m9_write_gate_wiring.py` 2030 年炸弹）**：`test_gateway_base_source_app_and_runtime_dream_run_forwarding`（第 1327–1394 行）用墙上时钟调用 `repo.add` 写记忆，却把 `dream_now` 写死为 `datetime(2030, 1, 1, tzinfo=UTC)` 配合 `stale_days=1`。从约 2029-12-31 起 `dream_run` 不再判定种子记忆陈旧，触发 `DID NOT RAISE WriteGateRejectedError` 导致 CI 必红。
3. **r4 §8 全目录日期炸弹扫描及新发现的 `(a)` 类开发侧炸弹**：
   - `tests/test_obsidian_projection.py::test_byte_identical_across_runs_and_clocks`：`_vault(tmp_path)` 默认以墙上时钟执行 `repository.supersede(...)`，写出的 `valid_to` 在整个 **2027 年** 含 `"2027"` 字符串，导致第 288 行 `assert "2027" not in _blob(tmp_path / "b")`（本意仅断言 `ObsidianProjector(clock=later)` 的 2027 年运行时间不泄漏）在 2027-01-01 起必红。
   - `tests/test_mcp_two_stage.py::test_two_stage_compat_matches_fts_without_embedder`（3 个 `as_of="2030-01-01..."` 用例）：`_vault(tmp_path)` 用墙上时钟调用 `add(...)` 写入记忆，而第 101–103 行（基线第 100–102 行）与断言行（基线第 136 行 `assert seen_any, case`）用写死的 `"2030-01-01"` 断言 `seen_any` 为真；从 2030-01-01 起新建记忆的 `created_at` 晚于 `as_of`，`fts`/`two_stage` 均返回空结果并必红。

不改的后果：误删模块时钟钉死不能及时暴露；`tests/test_obsidian_projection.py` 将在 2027-01-01 整年失败；`tests/test_mcp_two_stage.py` 与 M-2 将在 2030 年初失败，重演 N-1 类突然大面积红牌。

## 2. 有哪些可行方案？为什么选当前方案？

- **M-1 自检双路径 + 双端断言**：在 `test_pinned_review_clock_drives_candidate_expiry` 内调用不传 `now` 的 `batch_review_candidates(..., action="approve", candidate_ids=[cid_a, cid_b], dry_run=True)`，同时断言 TTL 内（`REVIEW_NOW`：`count == 2, missing_candidate_ids == []`）与超 TTL 后（`NOW + 31d`：`count == 0, sorted(missing_candidate_ids) == sorted([cid_a, cid_b])`），且验证不写入 `review-audit.jsonl` 与 `approved/`。原因：仅测 `+31 天` 一端在墙上时钟超过 2026-12-22 后也会返回 `count == 0` 从而抓不到「只钉 staging」变异；两端合用可实现任意墙上时钟下对缺失任一模块即刻报警，且绝不改动业务代码和原断言。
- **M-2 去墙钟化方案对比**：
  - 方案 A（选用）：`seeded = repo.add(...)` 后令 `dream_now = seeded.created_at + timedelta(days=30)`（`stale_days=1`）。优点：完全依赖注入的纪念点自身时间戳，不扩大 `_pin_review_clock` 范围，也不引入外部时间插件，三项原断言零修改。
  - 方案 B（弃用）：将 `memfw.core.repository` 加入 `_pin_review_clock` 并挂到该测试上。缺点：仅为此条增加模块级 monkeypatch 侵入，不如直接从返回值取时间自然、可靠。
- **两处新发现 `(a)` 类炸弹的最小修法**：
  - `tests/test_obsidian_projection.py`：给 `_vault()` 增加可选参数 `clock: Any = None`，仅 `test_byte_identical_across_runs_and_clocks` 传入 `clock=lambda: T0`（`2026-01-01`），使 `_vault` 的 `valid_to` 稳定在 `2026-01-01`，而第二次投影的 `later = FixedClock(T0 + timedelta(days=400))` 仍停在 `2027-02-05`，原断言 `assert "2027" not in _blob(tmp_path / "b")` 原封不动。
  - `tests/test_mcp_two_stage.py`：将 `_vault(tmp_path)` 内的 `Repository` 改为先绑定 `seeded_at = datetime(2026, 6, 1, tzinfo=UTC)` 再传入 `Repository(tmp_path / "vault", clock=lambda: seeded_at)`，使种子记忆时间固定在 `2026-06-01`（位于 `"2025-06-01"`/`"2025-12-31"`/`m-exp valid_to=2026-01-01` 之后，且位于 `"2030-01-01"` 与 `"2099-01-01"` 之前），不改任何测试用例参数或断言。

## 3. 扫描方法、盲区与归因规则

- **静态筛选**：对 `tests/`（257 个候选，含写死日期+关键字及 `os.utime`/`st_mtime`）与 `release_gates/`（0 命中）筛选，全部扫描范围写入临时清单。
- **动态拨钟（方法 A）**：在基线 `v0.8.2`（`4438e615`）上分别对 `T1=2026-12-31T23:59:00Z`、`T2=2027-12-31T23:59:00Z`、`T3=2030-06-01T00:00:00Z` 各执行 Mode P（仅产品模块）和 Mode PT（产品 + 测试模块，`CLOCK_SHIFT_TESTS=1`），共 6 轮，全部严格校验 `passed + failed + skipped + xfailed + xpassed + errors == collected`。
- **插件盲区（不进入仓库的 `clockshift.py`）**：
  1. 不平移 `time.time()`、`time.monotonic()`（例如 `fleet_compat.py` 积压计算）；
  2. 不平移以 `import datetime` 引用的模块；
  3. 不平移独立子进程中的时间（例如 `git pre-receive` 子进程钩子）；
  4. 文件系统 `mtime`/`ctime` 仍为真实宿主机时间（例如 `test_history_settled_archive` 的 `os.utime` 触发 `st_ctime` 回退与真实时钟比较）；
  5. `scripts.*` 等非 `memfw.*`/`tests.*` 前缀模块不在修补范围内（导致 `scripts/memfw_readonly_service.py` 在 `T2`/`T3` 出现伪影）；
  6. 模式 P 下测试自身在模块导入期或用例内用墙上时钟造出的历史/未来数据会与平移后产品时间错位；模式 PT 下测试内部继承 `datetime` 的类（如 `_PinnedDatetime`）会产生 metaclass 冲突；子类构造对象不能直接 `yaml.safe_dump` / pickle（因此 `clockshift.py` `now`/`utcnow`/`today` 返回普通 `datetime`/`date` 值并通过元类兼容 `isinstance`）。
- **归因规则**：每条失败经代码核查与反证/重跑严格归入 `(a)` 真日期炸弹、`(b)` 插件伪影（注明具体盲区类别）、`(c)` 与日期无关，无一遗漏。

## 4. 风险、失败发现与恢复

- 全卡仅修改开发侧测试文件和本 `design.md`，零产品逻辑与公共行为变化，对业务运行态无失败风险；测试侧唯一风险是 `tests/test_m9_write_gate_wiring.py` 原有 3 处格式差异（已记录基线 `ruff format --diff`，不扩大重排范围）。回滚只需还原对应测试提交即可。

## 5. 验证计划

1. 先于 M-1/M-2/新炸弹构造 Canon TDD 基线红证（py3.14 + py3.11），再完成最小修复并复测绿证；
2. 对 M-1 执行双变异测试（仅 `staging` / 仅 `review_batch`）并在 TTL 前（`2026-12-15`）和 TTL 后（`T2`）双端双版本验证必须捕获失败；
3. 定向运行 `tests/test_m9_write_gate_wiring.py` 及所有批量审阅相关测试、修改文件在实时/T1/T2/T3 下双版本全绿；
4. 运行 `ruff check .`、`ruff format --diff`、`mypy` 与 1 次隔离 py3.14 全量（经 `full-run.py`），并交由全新只读 `research` 子代理完成对抗自审。

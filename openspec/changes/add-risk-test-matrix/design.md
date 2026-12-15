# add-risk-test-matrix（测试侧整合修订）design

Target: `0.8.3-a`
Base (`STAGING_PRE_RISK`): `334e335f6dd8d404a3f55d7fd41e9adad1f14510`（含 `v0.8.2`、`agy-sliceA-r8`、`agy-g6f`、`agy-g3f`、`agy-delerr`、`agy-g5f`、`agy-083-cihygiene`、`agy-083-filelock` 与矩阵本体 `86449d81`）

> 本设计文档记录 `add-risk-test-matrix` 合入 `0.8.3-a` 时的测试侧整合修订（卡 `agy-risk`），依据：审计 #3（`claude-082-audit-risk.review.md` §2、§3、§7）、Codex 审计 #2（`codex-risk-matrix-audit2.codex-review.md`）、裁定（`planner-rulings-082-audit-batch1-20261208.md`、`planner-rulings-sliceA-audit1-20261207.md`）以及 2026-12-13 对 Q1–Q3 的批复。不改任何产品代码（`src/`、`packages/` 零改动）。

---

## 1. 要解决什么问题？不改会怎样？

`86449d81` 矩阵本体在集成基线 `STAGING_PRE_RISK` 上暴露两类必须随合入一并修正的问题（不改会拦发布或制造假绿）：

1. **绊线口径错位导致空真或失灵**：
   - **I-1（空真 XPASS）**：`tests/acceptance/risk_matrix/test_r3b.py::test_experience_draft_inherits_source_privacy` 仍使用 `memory:{source}`。按切片 A（`specs/memory-write/spec.md` 与 `specs/dream/spec.md`）定稿的 `mem:<id>` 格式，`memory:<id>` 解析不到来源并落回「无来源 → `local-private`」，因此即使体验草稿不继承隐私也能 XPASS；同时缺少公开来源（`mem:<public id>` → 非 `local-private`）的正对照。不改则会把假绿固化成永久通过测试。
   - **I-2 + M-1（已修缺口不翻转，且接受 `related_not_found`）**：`tests/acceptance/risk_matrix/test_r3.py::test_candidate_referencing_deleted_memory_is_flagged`（D0 `--runxfail` 实测：`GapAssertionError: ... "why": "status 'target-deleted' with its file present"`）只认 `tombstoned` / `expired+apply被拒`，不认 G3 交付的 `status: target-deleted` + `target_deleted: [...]`，导致 G3 合入后仍挂 strict xfail 失去回归保护；同时 `_apply_refused` 把单独的 `related_not_found` 也当成安全拒绝（M-1）。
   - **M-5（M-b 过渡口径残留）**：`test_r3.py::_ordinary_error` 仍用 `r"tombston|delet"` 正则文本匹配，让 `tombstone index corrupted`、`delete hook crashed`、`could not open tombstone db`、`deletion log unreadable` 被误判为拒绝。
   - **M-7（G5 开关默认关闭）**：`test_r4.py::test_r4_s1_conflicting_pair_with_labels_fleet` 的合成 vault 未设 `mcp.fleet_recall_labels: true`，在 `STAGING_PRE_RISK` 上仍 XFAIL，无法证明 G5 已修并守住回归。
2. **已修复的 12 条 strict xfail 与报告器运维边界**：
   - **去 xfail**：切片 A（9 条：G1 ×1、G3 lineage ×3、G2 ×5）、G3 级联（2 条）、G5（1 条）共 12 条缺口已在 `STAGING_PRE_RISK` 上闭合，不移除 strict xfail 则报告器 `new_failures` 非空、退出 1，发版门禁永远红灯。唯独 **G4 ×1**（`test_r2.py::test_attachment_proxy_hit_carries_source_trust_mark`）在 `0.8.3-a` 未立项，保留 strict xfail。
   - **M-2（`DEFAULT_TIMEOUT` 余量）**：审计 #3 在重负载（`load1` ≈ 100）下实测整轮 py3.14 耗时 2766 s、py3.11 耗时 2399 s，分别达到原默认值 3600 s 的 77% 与 67%；继续保留 3600 s 在高负载机器上容易无报告退出 3（失败关闭）。
   - **M-9（格式与单测 TMPDIR 依赖）**：`tests/unit/test_risk_derive.py:410` 未经 `ruff format`；`tests/unit/test_risk_matrix_report.py::test_hiding_paths_turn_red` 在 `TMPDIR` 位于工作区内时因 `suite` 标签与 `test_modskip.py` nodeid 前缀变化而失败。

---

## 2. 有哪些可行方案？为什么选这个，不选其他？

| 议题 | 采纳方案 | 否决方案与理由 |
|---|---|---|
| **Q1：切片 A 结构化墓碑码与拒绝口径** | 1. 直接写入与 `candidate-apply` 被拒（`_ordinary_error`）：**仅**接受 stdout JSON 对象含 `status == "tombstoned"` 且 `error` 为 `"tombstoned"`（或兼容 `error.code == "tombstoned"`，**不强求 `error.code`**）。移除 `r"tombston|delet"` 文本回退，彻底闭合 M-5。<br>2. 候选与输出标记（`_tombstone_mark` / `_flag`）：**仅**接受真布尔 `tombstoned: true`（YAML/JSON 解析为 `bool` `True`，位于顶层或 `metadata` 等自描述容器）或状态键 `status`/`state`/`lifecycle`/`code == "tombstoned"`；字符串 `"true"` 不再算标记（对齐 `specs/memory-write/spec.md:34`）。 | 字面按旧裁定强求 `error.code == "tombstoned"` 会导致切片 A 合入后真实拒绝 `{"error":"tombstoned","status":"tombstoned"}` 全部被判为普通错误；保留正则回退则 M-5 四类错误文本仍漏过。 |
| **I-2 / M-1：「已标出」判定口径** | `test_candidate_referencing_deleted_memory_is_flagged` **仅**在以下情况判为「已标出」：<br>(a) 顶层 `status == "target-deleted"` 且 `target_deleted` 列表含目标 `mid`（从候选文件 frontmatter/JSON 顶层读取，且与列表 `status` 不冲突）；或<br>(b) 候选带切片 A 结构化墓碑码（`_tombstone_mark` 为真，含 `status == "expired"` 时仅当 `candidate-apply` 以结构化 `status == "tombstoned"` 拒绝）。<br>单独的 `related_not_found`、普通 `expired` 或文件无标记消失均判为未标出。 | 放任 `status == "expired"` + 任意非零退出（包括 `related_not_found`）会造成 M-1 假绿；要求 G3 改用 `tombstoned` 则违背 `planner-rulings-082-audit-batch1-20261208.md:41-45` 与 Q1/Q2 批复。 |
| **Q2：I-2 翻转基线与反向验证树** | `test_candidate_referencing_deleted_memory_is_flagged` 期望在 `STAGING_PRE_RISK` 与 `v0.8.2`（`4438e615`，含 G3）上通过；反向验证使用 **`v0.8.1`（`c2dfd5b3`）**（不含 G3 与 G5）。切片 A 9 条与 I-1 公开来源正对照的反向验证使用 **`v0.8.2`（`4438e615`）**（含 G3/G5，不含切片 A）。 | 一律用 `v0.8.2` 做反向验证无法验证 G3 与 G5（`v0.8.2` 已包含它们）；仅在 `STAGING_PRE_RISK` 改配置可额外补证 G5 开关默认关闭的行为。 |
| **I-1：公开来源正对照** | 将 `test_experience_draft_inherits_source_privacy` 的 evidence 改为 `mem:{source}`；新增 `test_experience_draft_public_source_not_local_private`（无 xfail），evidence 写 `mem:<public id>`，要求至少存在一个显式隐私载体且至少一个取值不为 `local-private`。 | 仅检查 `c.get("privacy") != "local-private"` 在缺键（`v0.8.2`）时 `None != "local-private"` 会空真通过，故必须先要求至少一个显式非空 `privacy` 载体存在。 |
| **M-2 & Q3：`DEFAULT_TIMEOUT = 7200.0`** | 将 `eval/risk_matrix/report.py` 默认超时由 `3600.0` 调大至 `7200.0`（2 小时），同步更新 `tests/unit/test_risk_matrix_report.py` 与 `docs/evaluation.md`（Q3 批复允许写入该段落）。 | `3600.0` 在 `load1` ≈ 100 时余量仅 23%–33%（2766s / 2399s）；`7200.0` 提供 2.6× 以上余量且保留 `--timeout` 与超时退出码 3 的失败关闭语义。 |
| **M-9：`test_hiding_paths_turn_red` 去 TMPDIR 依赖** | 通过 `rm._suite_label(suite)` 计算预期 `suite` 标签与 `test_modskip.py` 预期 nodeid，同时保留「`str(suite)` 物理路径不得出现在 JSON 输出」的断言。 | 直接硬编码 `skip` 前缀通配会弱化对 `module_skipped` nodeid 的校验。 |

---

## 3. 请求和数据具体经过哪些步骤？状态保存在哪里？

- **验收执行流**：`python -m eval.risk_matrix --timeout 7200 --json <out>` 清理代理环境变量后拉起隔离 `pytest` 子进程跑 `tests/acceptance/risk_matrix/`，子进程仅通过 `memfw` CLI、`memfw-mcp`（原生与 `--fleet-compat`）及 `memfw-adapter-bm25s` 访问隔离在 `tmp_path` 下的合成 vault 与隔离 `HOME`/`MEMFW_CACHE_DIR`。
- **候选读取边界（I-2 / M-1）**：`test_candidate_referencing_deleted_memory_is_flagged` 先通过 `memfw candidates --include-expired` 核对列表状态，再直接读取候选文件的 YAML frontmatter / JSON 顶层校验 `status: target-deleted` 与 `target_deleted` 列表（因为 `memfw candidates` 列表项不展开 `target_deleted` 数组），必要时在临时副本上跑 `memfw candidate-apply --apply` 校验结构化拒绝 JSON。
- **状态保存**：无跨测试持久化状态；全部合成 vault 位于测试 `tmp_path` 下，矩阵结果仅写 stdout 及可选 `--json` 文件，套件哈希由 `tests/acceptance/risk_matrix/MANIFEST.sha256` 锁定（8 个 `.py` 文件按原顺序）。

---

## 4. 哪些地方可能失败？失败后如何发现、恢复或停止？

| 失败场景 | 发现方式 | 处理 / 恢复 |
|---|---|---|
| 任一预计翻转的绊线在 `STAGING_PRE_RISK` 上未通过 | D0 跑表或去掉 xfail 后 `eval.risk_matrix` 报 `new_failures` 非空（退出 1） | 按停止条件立即 STOP 上报协调方，不改 `src/`、`packages/` 掩盖失败 |
| I-1 正对照在 `v0.8.2` 或「恒 `local-private`」变异下通过 | 反向验证 / 变异运行出现 `1 passed` 而非 `1 failed` | 说明载体存在性或不等判断有漏洞，修正测试判据直至两项均失败 |
| I-2 在 `v0.8.1` 或「剥除 `target_deleted`」变异下通过 | 反向验证 / 变异运行出现 `1 passed` | 检查是否误放行了 `related_not_found` 或 `expired`，收紧 `_is_candidate_marked` |
| `ruff` / `MANIFEST.sha256` 顺序或格式破坏 | `ruff check .` 失败或 `shasum -a 256 -c MANIFEST.sha256` 不满足 8/8 OK | 必须在冻结 `MANIFEST.sha256` 前完成 `ruff check` 与 `ruff format` 并重算校验和 |
| 矩阵整轮超时或异常中断 | `eval.risk_matrix` 退出 3、stdout 为空、不写出 JSON（失败关闭） | 排查负载与 `--timeout` 参数；默认 7200 s 仍保持退出 3 失败关闭 |

---

## 5. 与 OpenSpec 草稿的偏离（Deviations）

1. **`inbox/openspec-draft/changes/add-risk-test-matrix/specs/risk-matrix/spec.md:7`**：草稿 `:7` 仍记述 G3 级联部分 reason 为 `closed by <后续 change，待定>`。实际 `fix-delete-derived-cascade` 已在 `v0.8.2` 合入且两条 G3 级联用例均已转绿并移除 xfail，因此本修订未将 reason 改写为 `closed by fix-delete-derived-cascade`（M-3 仅在仍保留 xfail 时适用）。草稿位于只读收件箱 `inbox/openspec-draft/`，按规矩不修改，交规格维护方同步 spec `:7` 与 `eval.md` 结果入口。
2. **经验草稿 `mem:<id>` 与公开来源正对照**：草稿 `specs/risk-matrix/spec.md:118-140` 尚未单列 `mem:<public id>` 正对照场景，本修订依据 `planner-rulings-sliceA-audit1-20261207.md:179` 与审计 #3 I-1 在 `test_r3b.py` 增补该正对照，且依据 CONVENTIONS 6.1「审计后补节点」不标 xfail。
3. **`DEFAULT_TIMEOUT` 与 `docs/evaluation.md`**：草稿 `design.md:33` 记述默认值 1800（r2 后调至 3600），本修订依据审计 #3 负载实测与 Q3 批复调至 `7200.0`，并同步 `docs/evaluation.md` 对应段落。
4. **结构化拒绝字段（Q1）**：早先裁定（`planner-rulings-risk-matrix-audit1-20261206.md:56,71-72`）曾提及 `error.code == tombstoned`，实际切片 A（`specs/memory-write/spec.md:33`）输出单行 JSON `{"error":"tombstoned","status":"tombstoned"}`。按 Q1 批复以 `status == "tombstoned"`（且 `error` 匹配）与候选真布尔 `tombstoned: true` 为准，不强求 `error.code`。

---

## 6. 验证计划与反向验证基线矩阵

- **主交付验证（`STAGING_PRE_RISK` + 本修订）**：
  - Python 3.14.8 与 Python 3.11.16 各自运行 `python -m eval.risk_matrix --timeout 7200 --json <out>`：期望退出 0、`ok=true`、`new_failures=[]`、`contract_errors=[]`、`known_gaps=1`（仅 R2 `G4` ×1），stdout 与 JSON 文件逐字节相同。
  - `--quiet` 隐私检查（无绝对路径、主机名或正文）；`--timeout 1` 失败关闭（退出 3、stdout 空、不写文件）。
- **反向验证与变异（全部在仓库外 `<隔离临时目录>/rev/` 临时副本执行）**：
  1. `v0.8.2`（`4438e615`）+ 本卡 `tests/acceptance/risk_matrix/`：切片 A 9 条 + I-1 正对照（共 10 条）全部失败。
  2. `v0.8.1`（`c2dfd5b3`）+ 本卡 `tests/acceptance/risk_matrix/`：G3 2 条 + G5 1 条（共 3 条）全部失败。
  3. `STAGING_PRE_RISK` 临时副本关闭 `mcp.fleet_recall_labels`：G5 用例失败。
  4. 临时变异 1（强制 experience draft 隐私恒为 `local-private`）：I-1 正对照失败。
  5. 临时变异 2（剥除候选 `target_deleted` 标记）：I-2 失败。
- **关闭态与门禁**：`git diff STAGING_PRE_RISK -- src packages` 为空；`memfw --help` 及子命令 help 与 `STAGING_PRE_RISK` 逐字节一致；两版 Python 跑 6 个核心单测/门禁文件；py3.14 经 `full-run.py` 跑一次全量；`ruff check .`、`ruff format --check`、`mypy` 全过。

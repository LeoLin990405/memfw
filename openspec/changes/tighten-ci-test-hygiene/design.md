# tighten-ci-test-hygiene design

## 1. 要解决什么问题？不改会怎样？

本 change 处理 0.8.2 发版审计遗留的两项 CI 与测试卫生问题（只改 `pyproject.toml` 的 ruff 豁免配置与开发侧测试，不修改 `src/`、`packages/`、`.github/`、`CHANGELOG.md` 或已冻结的 `tests/acceptance/**`）：

1. **ruff 整目录豁免过宽（r2 m-2）**：`pyproject.toml` 的 `[tool.ruff.lint.per-file-ignores]` 当前对 `"tests/acceptance/**"` 整树豁免了 `["F811", "E501", "I001", "B010", "F401", "UP035", "UP037"]`。在 `STAGING_WAVE_A`（`3726a629`）上实测，去除豁免后的 93 条违规全部集中在 4 个已有冻结套件目录（`add-native-hooks`、`conv_truncation`、`delete_cascade`、`fix-cjk-short-term-scoring`），其余 14 个验收目录均为 0 违规。若不收窄，后续新并入 `tests/acceptance/<new>/` 的套件即便出现 `F811`（重复定义）或 `F401`（未使用导入）也会被静默放过。
2. **开发单测 6 条大小写 skip 缺少 STRICT 开关（r3 m-3）**：`tests/test_delete_cascade.py:1738`（1 条）、`tests/test_delete_cascade_r4.py:713`（经 `_case_vault` 覆盖 4 条）、`tests/test_gemini7_working_graph_rev3_fixes.py:326`（1 条）在检测到大小写敏感卷时直接调用 `pytest.skip(...)`，无法在 Linux CI 等环境通过环境变量强制暴露前置条件缺失；同时 `CHANGELOG.md` 0.8.2 节中对剩余 skip 的描述也容易让读者误以为只剩两类前提 skip。

不改的后果：新验收套件的 lint 缺陷继续静默合入；CI 式大小写敏感卷上这 6 条开发单测只能静默跳过而无法按 C-2 原则强制失败；`CHANGELOG.md` 已知限制说明不够准确。

## 2. 有哪些可行方案？为什么选当前方案？

### 2.1 ruff 豁免收窄口径（Q2）
- **方案 A（选用，按 Q2 裁定）**：删除 `"tests/acceptance/**"` 通配键，替换为 D0 在 `STAGING_WAVE_A` 上用锁内 ruff（`0.17.1`）与最新 ruff（`0.17.7`）实测确认的 4 个精确目录键及其各自实际违反的规则子集：
  - `"tests/acceptance/add-native-hooks/**"` = `["E501"]`
  - `"tests/acceptance/conv_truncation/**"` = `["E501", "F811", "I001"]`
  - `"tests/acceptance/delete_cascade/**"` = `["E501", "F401", "I001"]`
  - `"tests/acceptance/fix-cjk-short-term-scoring/**"` = `["B010", "F401", "I001", "UP035", "UP037"]`
- **方案 B（弃用）**：4 个目录都保留全套 7 条规则。缺口：这 4 套日后若修订，本不存在的规则（如 `add-native-hooks` 新增 `F401`/`F811`）也会被继续静默放过，违背 r2 m-2 初衷。

### 2.2 STRICT 开关命名与辅助设计（Q1 / Q3）
- **方案 A（选用，按 Q1 裁定）**：新建共享测试辅助 `tests/_case_fs.py`，读取独立环境变量 `MEMFW_REQUIRE_CASE_INSENSITIVE_FS`（`os.environ.get(..., "").strip() == "1"` 时为开）。理由：① 6 条测试中有 1 条测的是 working graph 边界而非 delete cascade，复用 `MEMFW_DELETE_CASCADE_STRICT` 会造成语义错位；② 开发侧已有按前提命名的先例 `MEMFW_REQUIRE_UV`（`tests/test_notebook_catalog_packaging.py`）；③ 冻结在 `MANIFEST.sha256` 中的验收套件保持零改动。
- **方案 B（弃用）**：复用 `MEMFW_DELETE_CASCADE_STRICT`。缺点：语义与 working graph 测试不符。
- **旧 skip 范围（Q3 裁定）**：0.8.1 及更早的 9 处同类大小写 skip（分布于 7 个测试文件，其中 1 处反向要求大小写敏感）本卡不改，保留原样并登记到交付报告的 0.8.4 backlog，避免扩大合并冲突面。

## 3. 请求与数据流、状态保存位置

- **ruff 配置流**：`ruff check` 读取仓库根目录 `pyproject.toml` 的 `[tool.ruff.lint.per-file-ignores]`，仅对命中的 4 个验收目录按各自规则集放行；`tests/acceptance/` 下任何新建目录或其他 14 个目录均走默认完整规则集 `["E", "F", "I", "UP", "B"]`。无运行时状态落盘。
- **大小写 STRICT 开关流**：
  1. 3 个测试文件保持各自原有的文件系统大小写探测逻辑（`_case_insensitive(tmp_path)` 或 `not working_alias_dir.exists() or not os.path.samefile(vault, working_alias_dir)`）不变；
  2. 当探测判定当前卷大小写敏感（不满足前提）时，调用 `tests/_case_fs.py` 的辅助函数 `skip_or_fail_case_insensitive(reason)`；
  3. 该辅助只在当前 pytest 进程内读取 `os.environ.get("MEMFW_REQUIRE_CASE_INSENSITIVE_FS", "").strip() == "1"`：
     - 为 `"1"`（strip 后）：调用 `pytest.fail(msg, pytrace=False)`；
     - 其他值或未设置：调用 `pytest.skip(msg)`；
     - 两条路径的提示文案均显式包含环境变量名 `MEMFW_REQUIRE_CASE_INSENSITIVE_FS`，且不拼接任何路径字符串（确保不含绝对路径）。
  4. 状态仅存在于当次 pytest 进程的 `os.environ`，产品代码 `src/` 与子进程均不读取该变量。

## 4. 可能失败的地方、如何发现、恢复或停止

- **风险 1（ruff 规则漏列或多余）**：若后续合并引入新违规，或漏列已有规则，CI `ruff check` 会立即报红；通过「探针红->绿」与「12 次逐条删减规则变异实验」可证明每条豁免既充分又必要。
- **风险 2（误改测试探测条件或断言 / 误触 `tests/acceptance/**`）**：交付前校验 `git diff STAGING_WAVE_A..HEAD -- tests/acceptance` 为空、18 个目录 `MANIFEST.sha256` 校验全过、3 个改动测试文件的 diff 仅含 import 与 skip 调用替换。
- **风险 3（环境与格式问题）**：`tests/test_delete_cascade.py` 与 `tests/test_delete_cascade_r4.py` 在基线已有预存 `ruff format` 差异，本卡不重排无关代码行，仅保持新增与修改行格式合规；若发现任意超出允许文件清单的改动立即停止修复。
- **恢复方式**：本卡只改 lint 配置和开发侧测试辅助，回滚只需还原对应提交即可，对产品运行态零影响。

## 5. 偏离记录

- **基线提交**：任务单模板文本提及 `v0.8.2`（`4438e615`），实际集成工作树基线为 `STAGING_WAVE_A`（`3726a6292bf71695d2bc629aa1105910a1e25ddc`），`v0.8.2` 为其祖先。
- **`CHANGELOG.md` 行号偏移**：在 `STAGING_WAVE_A` 上，目标段落「Two precondition skips remain there: ...」位于 `CHANGELOG.md:825-834`（第 831 行），而非任务单按早期提交所记的 `669-678` 行。交付报告中的改写建议将以实际行号 `825-834` 为准并注明对应。
- **验收清单数量**：`tests/acceptance/` 下共有 18 个子目录均存在 `MANIFEST.sha256`，除复核有 ruff 豁免的 4 个目录外，全部 18 个 manifest 均执行校验通过。
- **最新 ruff（`0.17.7`）对 `scripts/eval_locomo.py` 的预存 F402**：在基线 `STAGING_WAVE_A` 及交付状态上，锁内 `ruff 0.17.1` 下两条命令（CI 路径与 `.`）均 `All checks passed!`；而独立 venv 中最新 `ruff 0.17.7` 下 CI 命令（`src/memfw tests packages/adapters packages/memfw-pipeline packages/memfw-wiki-gate`）`All checks passed!`，但 `ruff check --no-cache .` 在基线即因 `scripts/eval_locomo.py:102:27` 报 1 条 `F402`（`Import count from line 21 shadowed by loop variable`）。`scripts/` 不在本卡允许修改范围内，按最保守原则不触碰该文件，在报告中如实单列。

## 6. 验证计划

1. **D0 基线重测**：在 `STAGING_WAVE_A` 上使用锁内 `ruff 0.17.1` 与独立 venv 最新 `ruff 0.17.7` 重测 `tests/acceptance` 无豁免违规分布，并用 `--collect-only` 与双版 Python 运行确认 6 条用例在 APFS 上均为 `6 passed`。
2. **D2 探针与规则变异**：临时放置 `tests/acceptance/_lint_probe/test_probe.py`（`import os`）确认基线放行、交付报 `F401` 后立即删除；对 4 个目录共 12 条规则逐一剔除做变异验证，确认 12 次均报出对应违规。
3. **D3 Canon TDD**：先写仅调用 `pytest.skip` 的 `tests/_case_fs.py` 桩实现与 `tests/test_case_fs_strict.py`，在 py3.14 / py3.11 下确认 `=1`/`" 1 "` 用例红灯；再实现环境变量判断转绿，覆盖未设/`0`/`""`/`true`/`yes`/`1`/` 1 ` 及不含绝对路径断言。
4. **D4 双版定向与全量**：py3.14 与 py3.11 在未设及 `MEMFW_REQUIRE_CASE_INSENSITIVE_FS=1` 下跑通 6 条用例（`6 passed, 0 skipped`）、3 个改动文件 + `test_case_fs_strict.py` + `tests/acceptance/delete_cascade/`（含 `MEMFW_DELETE_CASCADE_STRICT=1`）；两版 ruff、format check、`mypy`、隔离 `full-run.py`（py3.14，不设 `MEMFW_CACHE_DIR`）全量并逐条归因；最后由只读 `research` 子代理对抗自审。

# Memory Write v1 契约（Unified Write Gate & Staging）

**状态：W0 契约，定义 `memfw.meta.write_gate` 与 `memfw.meta.staging` 的公开接口与安全边界。**

本契约统一所有 6 条记忆候选写入路径的校验、来源盖章、硬拒、隔离、非阻塞 lint 标记、服务端 frontmatter 渲染与原子暂存。任何路径通过本门禁后，**只写入 `_candidates/` 暂存区，永远不直接修改权威记忆库**（`authority: false`）。

---

## 1. 模块与导出

- `memfw.meta.write_gate`：纯确定性写入门禁与服务端 Markdown/frontmatter 渲染（无网络、无云端模型、无文件系统写入）。
- `memfw.meta.staging`：基于文件锁与 `openat`/`O_NOFOLLOW` 目录描述符的原子暂存、配额统计、评审队列读取、隔离区读取与 30 天过期清理。
- `memfw.meta`（`__init__.py`）：重导出 W0 的公开类型与函数。

常量：

- `ENTRY_PATHS = ("remember", "propose", "import", "candidates", "dream", "conversation-links")`
- `LINT_VERSION = "memory-write-v1"`
- `DEFAULT_VALIDATOR_VERSION = "epistemic-gate/1"`
- `MAX_CONTENT_BYTES = 65536`（64 KiB UTF-8）
- `DEFAULT_LONG_CONTENT_CHARS = 1500`
- `DEFAULT_SESSION_LIMIT = 3`
- `DEFAULT_DAILY_APP_LIMIT = 20`
- `QUARANTINE_TTL_DAYS = 30`

---

## 2. 六条入口路径与结构化输入

### 2.1 `EntryPath`

仅接受以下 6 个值，任何未知值抛出 `WriteValidationError`（`ValueError` 子类），且不触碰磁盘：

| `entry_path` | 用途 | 正常暂存目录（相对 vault 根） |
|---|---|---|
| `remember` | agent / MCP / CLI 记忆提交 | `_candidates/remember/` |
| `propose` | 修改、合并、supersede 等提案候选 | `_candidates/propose/` |
| `import` | OKF 或外部受控导入候选 | `_candidates/import/` |
| `candidates` | 通用/capture 候选队列写入 | `_candidates/candidates/` |
| `dream` | `memfw dream` 产出候选 | `_candidates/dream/` |
| `conversation-links` | 会话引用/关系链接候选 | `_candidates/conversation-links/` |

### 2.2 `WriteRequest` 与 `SourceContext`

`WriteRequest` 接受结构化参数（也可用 `coerce_write_request(mapping)` 从字典构造）：

- 必填：`entry_path: EntryPath`、`content: str`（去首尾空白后非空，UTF-8 字节数 `<= MAX_CONTENT_BYTES`）。
- 候选内容与认识论字段：
  - `title: str | None = None`（缺省或全空白时由服务端合成标题并标记 `missing_title`）
  - `memory_type: str | None = None`（传给 epistemic 校验器的 `type` 字段，如 `None`、`"experience-point"`、`"open-question"`；候选文件自身保留 `type: "candidate"` 并在设置时记录 `memory_type`）
  - `epistemic: str | None = None`（`experience | fact | judgment | inference`）
  - `causal: str = "none"`（`none | association | hypothesis | verified`）
  - `causal_record: Mapping[str, Any] | None = None`
  - `limitations: tuple[str, ...] = ()`
  - `experience: Mapping[str, Any] | None = None`
  - `open_question: Mapping[str, Any] | None = None`
  - `evidence: tuple[str, ...] = ()`
  - `privacy: str | None = None`（合法值为 `public | shared | local-private`；未提供时服务端按 fail-closed 有效隐私 `local-private` 处理，并标记 `missing_fields`）
  - `tags: tuple[str, ...] = ()`
  - `related: tuple[str, ...] = ()`
  - `kh_refs: tuple[str, ...] = ()`
  - `links: tuple[Mapping[str, Any], ...] = ()`（结构化因果/引用边，见 §4.2）
  - `tenant: str = ""`
  - `valid_to: str | None = None`
  - `proposal_id: str | None = None`（若提供须满足 `^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$`；未提供时服务端生成唯一 id）
  - `target_ids: tuple[str, ...] = ()`
  - `operation: str | None = None`
  - `source: str | None = None`
  - `provenance: str | None = None`
  - `previous_causal: str | None = None`
  - `evidence_classes: Mapping[str, EvidenceClass] | None = None`
  - `extra: Mapping[str, Any] = {}`（保留键 (Leo 2026-11-25, 070-N36)：`extra` 中出现以下任一键名即以 `WriteValidationError` 拒绝，不写盘：`privacy`、`privacy_class`、`sensitivity`、`sensitivity_class`、`authority`、`actor`、`human_decision`、`source_*`、`lint_*`、`quarantine*`、`status`、`lifecycle`、`entry_path`、`created_at`、`recorded_at`。这些键由服务端或下游读取，agent 不能借 `extra` 自行声明。capture 入口原来写的 `extra.source_id` 因此改名为 `extra.capture_source_id`（Leo 2026-11-26），读取方要认这个新键名）
- 来源与模式字段：**v1.1（Claude 2026-11-22，安全审查）起，`actor`、`human_decision`、`previous_causal`、`provenance`、`source_app` 只认服务端的 `SourceContext`**；`WriteRequest` 里带了这些字段就拒绝（原因码 `request_identity_override`），不能用来覆盖；字段值为 `None` 等于没带，不触发拒绝 (Leo 2026-11-25, 070-N34)，`human_decision` 仍只认 `SourceContext`。理由：agent 自己的请求不能声称「人已经批准」。原文是「可在 `WriteRequest` 显式传入，否则回落到 `SourceContext`」，已作废：
  - `actor: str = "agent"`、`human_decision: bool = False`
  - `source_app: str | None = None`
  - `source_session: str | None = None`
  - `source_path: str | None = None`
  - `test_mode: bool | None = None`（fail-closed：`context.test_mode or bool(request.test_mode)`，服务端开启 `test_mode=True` 后请求无法降级关闭）
  - `created_at: datetime | None = None`（若提供必须带时区，规范化为 UTC ISO-8601；未提供则取当前 UTC 时间。类型 (Leo 2026-11-25, 070-N39)：只收带时区的 `datetime`；不带时区的 `datetime`、ISO 字符串或其他类型一律报 `WriteValidationError`）

`SourceContext.from_env(environ=None, *, client_name=None, ...)` 按顺序解析 `FLEET_MEMORY_APP` -> `MEMFW_APP` -> `client_name` -> `"unknown"`（空值回退 (Leo 2026-11-25, 070-N37)：某一来源为 `""` 或纯空白时都算未设置，继续往下一个来源回退），并读取 `FLEET_MEMORY_TEST_MODE`（`"1"`/`"true"`/`"yes"` 为真）。不调用 `from_env` 时门禁不读取进程环境变量，保持纯函数确定性。

---

## 3. 服务端 Frontmatter 渲染与 `---` 中和

1. **绝不解析正文**：服务端**永远不从 `content` 解析 YAML frontmatter**。即使用户传入以 `---\nauthority: true\n---` 开头的 `content`，其中的键也绝不会进入候选文件的 frontmatter。
2. **安全 YAML 序列化**：frontmatter 中所有字符串字段（`title`、`source_app`、`source_session`、`source_path`、`tags`、`evidence`、`kh_refs`、`links` 等）一律用单行双引号 YAML 标量输出（转义换行与控制字符），并校验渲染后的 frontmatter 块中绝不包含 `\n---\n` 或 `---\n`。
3. **正文标题保障**：若去空白后的 `content` 首行不是 Markdown 标题（`^#{1,2}[ \t]+\S`），服务端自动在正文第一行渲染 `# <title>\n\n`。
4. **`---` 分隔符中和**：正文内匹配独立 YAML 分隔符行（`^(?P<indent>[ \t]*)(---)(?=[ \t]*(?:$|#))`）的行转义为 `\g<indent>\---`，防止任何解析器将正文内容误判为 frontmatter 结束或第二段 frontmatter，同时在 `lint_flags` 记录 `frontmatter_delimiter_escaped`。
5. **内容哈希一致性**：`content_hash = "sha256:" + sha256(rendered_body.encode("utf-8"))`，与文件落盘格式 `---\n<yaml>\n---\n\n<rendered_body>\n` 严格一致，能直接通过 `memfw.storage.candidate_files.read_candidate` 与 `validate_candidate_hash` 校验。

### 3.1 强制来源盖章字段

所有成功暂存的文件（含评审区与隔离区）frontmatter 均由服务端强制写入：

- `source_app`：规范化后的应用名（缺失或空白时为 `"unknown"`；若包含 `/`、`\`、`..` 或 NUL 则直接以 `WriteValidationError` 拒绝）
- `source_session`：会话键（未提供时生成不含真实主机名的安全本地会话键 `local:<pid>:<timestamp>`）
- `source_path`：来源逻辑路径或入口标识（未提供时默认 `f"entry:{entry_path}"`）
- `lint_version`：`LINT_VERSION`
- `validator_version`：所用校验器版本字符串（默认 `DEFAULT_VALIDATOR_VERSION`）
- `created_at`：UTC ISO-8601 时间戳
- `recorded_at`：落盘时的服务端 UTC ISO-8601 时间戳
- `entry_path`：6 条入口之一
- `authority`: 固定 `false`
- `lint_flags`: 字符串列表（按规范顺序去重）

---

## 4. 三类硬拒（Hard Rejects）

发生硬拒时，门禁返回 `accepted=False, rejected=True, quarantined=False`，**绝不写入磁盘**，且 `GateDecision` 与 `StageResult` 的 `title`/`rendered_body`/`rendered_markdown`/`frontmatter` 均置空，不回传待写正文。

### 4.1 秘密扫描（`secret_scanner`）

- 门禁通过注入 `secret_scanner: Callable[[str], Sequence[str]]` 扫描 `title`、`content`、`evidence`、`tags`、`kh_refs` 与 `links` 文本字段。
- 公共包默认实现为 `noop_secret_scanner`（返回 `[]`），测试替身为 `FakeSecretScanner`（只匹配测试显式配置的合成 canary 字面量）。**公共包绝不包含任何真实秘密正则表或私有模式。**
- 任一规则命中即硬拒：
  - `rejected: True`
  - `reason: "secret"`
  - `rule: "<matched_rule>"`（首个命中规则名；`rules` 保留全部规则名，已清洗）
  - `hint`: 包含 `[REDACTED]` 替换重试提示（例如指示将匹配到的值替换为 `[REDACTED]` 后重试），**绝不回显任何匹配到的秘密原文或上下文片段**。

### 4.2 认识论过度断言（`epistemic_validator`）

- 门禁通过注入 `epistemic_validator` 执行检查，默认即 `memfw.core.epistemic.validate_epistemic_write`。
- **唯一的 epistemic 硬拒来源就是 `epistemic_validator` 的裁决**；门禁不另设比 `validate_epistemic_write` 更严的自定义硬拒规则（例如非人类写入允许 `causal="hypothesis"`；`epistemic="fact"` 且 `causal="none"` 时仅标 `lint_flags` 而不硬拒）。
- 若 `links` 非空，每条带有 `epistemic`/`causal`/`causal_record`/`limitations`/`evidence` 的边也会逐条调用同一 `epistemic_validator`（边未声明 `epistemic`/`causal` 时默认 `epistemic=None, causal="none"`）。
- `epistemic_validator` 抛出 `IntegrityError` 或 `ValueError` 时硬拒：
  - `rejected: True`
  - `reason: "epistemic"`
  - `rule: "epistemic_gate"`
  - `hint`: 校验器返回的错误信息。

### 4.3 硬配额上限（`hard_quota_limit` / `quota_mode`）

`QuotaConfig` 参数：

- `session_limit: int = 3`（单 `source_session` 正常暂存上限）
- `daily_app_limit: int = 20`（单 `source_app` 当日 UTC 总暂存上限）
- `hard_quota_limit: int | None = None`（硬拒绝上限；同时作用于当前 `source_session` 计数与当前 `source_app` 当日计数）
- `quota_mode: Literal["quarantine", "reject"] = "quarantine"`（超额默认分流进隔离区，也可配置为 `"reject"` 直接硬拒）

计数规则：基于磁盘 `_candidates/` 下全部候选文件（含评审区与 `quarantine/`）的 frontmatter 现算当日 UTC（`created_at` 日期部分匹配当前 UTC 日期）同 `source_app` 计数，以及同 `source_session` 计数。

触发顺序：

1. 若 `hard_quota_limit is not None` 且 `session_count >= hard_quota_limit` 或 `daily_app_count >= hard_quota_limit` -> **硬拒**（`rejected: True, reason: "hard_quota_limit", rule: "hard_quota_limit"`）。
2. 否则若 `session_count >= session_limit` 或 `daily_app_count >= daily_app_limit`：
   - 若 `quota_mode == "reject"` -> **硬拒**（`rejected: True, reason: "hard_quota_limit", rule: "hard_quota_limit"`）。
   - 若 `quota_mode == "quarantine"` -> **隔离**（写入 `_candidates/quarantine/<safe_app>/`，`quarantine_reason` 为 `"quota_exceeded_session"` 或 `"quota_exceeded_daily"`）。

---

## 5. 隔离区（Quarantine Isolation）

满足以下任一条件（且未触发 3 类硬拒）时，候选写入隔离区 `_candidates/quarantine/<safe_app>/<filename>.md`：

1. `test_mode=True` -> `quarantine_reason = "test_mode"`
2. `source_app`（忽略大小写）以 `eval-` 开头 -> `quarantine_reason = "eval_app"`
3. `source_app` 为 `"unknown"`（含缺失/空白规范化结果）-> `quarantine_reason = "unknown_source_app"`
4. `quota_mode == "quarantine"` 下触发 `session_limit` 或 `daily_app_limit` 超额 -> `quarantine_reason = "quota_exceeded_session"` / `"quota_exceeded_daily"`

隔离区不变量：

- 文件 frontmatter 带 `quarantined: true`、`quarantine_reason`、`quarantine_reasons`、`lifecycle: "quarantined"`、`status: "quarantined"`、`expires_at`（`created_at + 30 天` UTC ISO-8601）、`authority: false`。
- `list_reviewable_candidates(vault, ...)` **绝不返回** `_candidates/quarantine/` 下的任何文件，也过滤任何异常带有 `quarantined: true` 的文件。
- `list_quarantined_candidates(vault, ...)` 仅枚举 `_candidates/quarantine/`。
- `cleanup_expired_quarantine(vault, *, now=None, ttl_days=30, dry_run=False)` 仅清理 `_candidates/quarantine/` 下超过 30 天 TTL 的过期文件，绝不触碰评审区或权威记忆库。

---

## 6. 非阻塞 `lint_flags`

所有非硬拒问题均作为字符串标签写入 frontmatter `lint_flags` 与返回结果，**不阻止暂存**：

| 标记 | 触发条件 |
|---|---|
| `missing_title` | 请求未提供有效 `title`，服务端从正文或入口合成标题 |
| `missing_fields` | `privacy` 或 `epistemic` 未显式提供 |
| `too_long` | `len(content.strip()) > quota.long_content_chars`（默认 1500 字） |
| `transient_pattern` | 命中临时任务状态/待办特征（如 `TODO`/`FIXME`/`WIP`/`进行中`/`待办`/`临时` 等） |
| `multi_fact` | 正文包含多条列表项、多子标题或多段落复合事实 |
| `host_or_path_canary` | 正文含通用 IPv4、`.local`/`.lan`/`.internal` 主机名、邮箱或通用 OS 用户目录前缀（仅通用模式，不含私人真实数据） |
| `duplicate_title` | 与同暂存评审区现有未过期候选（或传入查重集合）标题重复 |
| `duplicate_kh_ref` | 与现有未过期候选（或传入查重集合）的 `kh:` 引用重复 |
| `fact_without_raw_evidence` | `epistemic == "fact"` 但 `evidence` 中无 `raw` 类指针 |
| `unrecognized_evidence_prefix` | `evidence` 条目既不是 `raw`/`link`/`chat`/`generated`/`observation`，也不以 `kh:`/`mem:`/`conv:` 开头（(Leo 2026-11-25, 070-N39)：`raw`/`link`/`chat`/`generated`/`observation` 指证据类别，不是字面前缀；各类别对应的前缀清单以 meta-rule-v1 §1 `evidence` 行的表为准） |
| `eval_marker_warning` | 含评测题号样式标记（如 `KS01`/`KX02`/`eval-1`） |
| `transcript_recap_pattern` | 含会话复述句式 |
| `frontmatter_delimiter_escaped` | 正文中原有 `---` 分隔行已被服务端转义中和 |

---

## 7. 原子暂存与安全不变量

- `stage_write` 在 `<vault>/_candidates/.write-gate.lock` 文件锁保护下完成配额计数、查重与落盘，防止并发写入突破配额。
- `_candidates` 及所有子目录使用 `O_NOFOLLOW` 打开并验证解析路径严格位于 `vault` 根下；遇到符号链接立即抛出 `StagingError`，不写入任何内容。
- 每个候选文件先写入临时文件并 `flush` + `os.fsync`，再通过 `os.link` 原子发布到目标文件名，不覆盖已有不同内容文件。
- 若提供 `proposal_id` 且目标目录已存在同 `proposal_id`、同 `content_hash` 的文件，按幂等复用处理；若 `content_hash` 不同则抛出 `StagingError`。
- 公开代码中不出现真实密钥/正则、真实主机名、真实 IP、真实路径或真实笔记标题；所有门禁与暂存全程本地确定性运行，不访问网络、不调用云端模型。

<!-- MILESTONE:CONTRACT -->

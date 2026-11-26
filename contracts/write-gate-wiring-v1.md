# 记忆写入门禁接线与批量候选审查契约 v1.2 (`write-gate-wiring-v1`, M9)

状态：规范（v1.2：I-1 硬前提 + 可选只读私钥隔离探测 + 上线清单补充；完整继承 v1.0/v1.1 既有规范）。实现必须遵守本契约，不得反过来改契约迁就代码。

本契约定义 **将确定性写入门禁（`memfw.meta.write_gate` / `memfw.meta.staging`）接入 6 条真实写入路径**，以及 **人审唯一权限的批量候选审查、审计留痕与安全应用（`memfw.meta.review_batch` / `candidate-apply`）**。

> **显式安全边界**：
> 1. 模式开关默认必须为 `off`，绝不私自修改任何本机 agent 配置、MCP 启动参数或线上 `vault.yaml`；**v1.1 起模式解析采用只收紧不放松原则**；
> 2. 任何写入路径通过门禁后 `authority` 恒为 `False`，绝不绕过人类审查直接写入权威 `memories/`；
> 3. 批量审查批准/拒绝仅认服务端与可验证人类凭证构造的 `SourceContext(actor="human", human_decision=True)`；任何 agent 请求、环境变量缺失配合 `--confirm-human`、或伪造 frontmatter 一律拒绝（`request_identity_override` / `HumanApprovalRequiredError`）。

---

## 1. 模式开关与只收紧原则（`off` / `shadow` / `enforce`）

固定三种模式（`WriteGateMode = Literal["off", "shadow", "enforce"]`），默认值严格为 **`off`**，严格度排序为 **`off` (0) < `shadow` (1) < `enforce` (2)**：

| 模式 | 检查执行 | shadow 日志 | 隔离/拒收效力 | 默认状态 |
|---|---|---|---|---|
| `off` | 不调用规则与秘密扫描 | 不写 | 无拦截（保持原有行为零回归） | **默认** |
| `shadow` | 完整调用 `WriteGate`（含配额、秘密、认识论、身份覆盖、lint 标记） | 尽力追加无正文事件 `memory-write-shadow/1` | 不拦截、不进隔离区（始终 `allowed=True`） | 关闭 |
| `enforce` | 完整调用 `WriteGate` | 不强制写（可配同日志或直接执行门禁） | 硬拒项抛出 `WriteGateRejectedError`；隔离项按契约落隔离区，且入口**不得**再落正常暂存区或事件流 | 关闭 |

**只收紧不放松解析（Tighten-Only Resolution，v1.1）**：
1. 必须解析全部非空配置源：`<vault>/vault.yaml` 的 `runtime.write_gate.mode`（`O_NOFOLLOW` 拒 symlink）、环境变量 `MEMFW_WRITE_GATE_MODE`、以及调用方显式传入参数 `mode`；
2. 取三者（缺省为 `"off"`）的最高严格度 `max(vault_mode, env_mode, arg_mode)`；
3. **环境变量与调用参数只能收紧（如 `off -> shadow -> enforce`），绝不能把 `vault.yaml` 已配置的 `enforce` 或 `shadow` 降级**（例如 `vault.yaml: enforce` + `MEMFW_WRITE_GATE_MODE=off` 结果仍为 `"enforce"`）。

**Fail-Closed 约束**：任何非空未知模式字符串（env、YAML 或显式参数，如 `"strict"`、`"1"`、非字符串）**一律抛出 `ValueError`**，即使更高层已设 `"enforce"` 也绝不忽略非法配置，也绝不静默降级为 `"off"`。

---

## 2. 端口抽象与 6 条写入入口接线

### 2.1 分层端口（零 `L3 -> L3` 横向耦合）

为维持 `tests/test_architecture_layers.py` 分层约束（`L3` 能力模块不得相互直接导入、`memfw.ports` 仅用 Python 标准库）：
- `src/memfw/ports/write_gate.py`（`L0-ports`，纯标准库）定义：
  - `WriteGateMode = Literal["off", "shadow", "enforce"]`
  - `WriteGateOutcome`（不可变结果：`mode`, `allowed`, `would_reject`, `would_quarantine`, `rejected`, `quarantined`, `rule`, `rules`, `quarantine_reasons`, `lint_flags`, `reason`, `staged_path`, `idempotent_reuse`）
  - `WriteGateRejectedError(ValueError)`（携带 `outcome` 与固定 `rule`）
  - `WriteGateHook`（`Protocol`：`check_write(vault, *, entry_path, content, title=..., ...) -> WriteGateOutcome`）
  - 默认钩子注册与纯标准库 fail-closed 探测：`register_default_write_gate_factory` / `resolve_default_write_gate_hook`（若配置解析为 `enforce` 但未注册钩子实现，直接抛出 `WriteGateRejectedError(..., rule="write_gate_hook_unconfigured")`）。
- `src/memfw/meta/wiring.py`（`L3-capability`）实现 `MetaWriteGateHook(WriteGateHook)`，在导入时自动向端口层注册默认工厂，并由 `L4-runtime`（`memfw.runtime`）与 `L5-interface`（`cli.py`、`dream/cli.py`、`experience/cli.py`、`capture/cli.py`）显式组装注入。

### 2.2 六条真实入口路径清单

覆盖 `ENTRY_PATHS = ("remember", "propose", "import", "candidates", "dream", "conversation-links")` 全部 6 条路径（含全部子实现与适配器）：

| `entry_path` | 真实代码入口与注入点 | v1.1 安全与隔离行为 |
|---|---|---|
| `remember` | `memfw.runtime.memories:stage_remember` & `Runtime.remember` | `shadow` 记日志放行；`enforce` 拒绝时抛 `WriteGateRejectedError`，隔离时仅写 `_candidates/quarantine/` |
| `propose` | `memfw.experience.candidate:stage_candidate`（CLI `memfw experience` 注入）& `memfw.cli:record_proposal` | `record_proposal` **只从服务端环境变量 `SourceContext.from_env()` 读取身份与配额归属，绝不信任 `--agent-id` 冒充身份或绕过配额**；`enforce` 拒绝或隔离时不追加提案事件（隔离项返回隔离状态与 `staged_candidate`） |
| `import` | `memfw.okf.importer:import_okf`（CLI `memfw okf import` 注入） | 每篇待暂存概念经 `write_gate_hook` 评估；`enforce` 硬拒转 `OkfImportError` 整包拒收；失败回滚将新建隔离文件通过 `dir_fd` 移入 `_candidates/_trash/` |
| `candidates` | `memfw.ports.staging:stage_candidates`、`memfw.ports.reference.ingestors:{JsonIngestor,MarkdownIngestor}` & `memfw.capture:CaptureSession._stage_candidate`（`capture/cli` 注入） | 所有参考 ingestor（JSON 与 Markdown）及 `CaptureSession` 均强制经过 `write_gate_hook`（未显式传入时使用默认已注册钩子，无钩子且 `enforce` 时 fail-closed）；**`enforce` 下返回 `quarantined=True` 时，仅落 `_candidates/quarantine/`，绝不再写入正常 `_candidates/` 目录或 `CaptureSession.items()`** |
| `dream` | `memfw.dream.run:run_dream`、`memfw.dream.stage:stage` & `memfw.dream.skills.run:{run_skills,stage_candidate}`（`dream/cli` & `runtime/dreams` 注入） | `dream run` 与 `dream skills`（含 `stage_candidate`）均接入 `write_gate_hook`；`enforce` 下拒绝或隔离不得创建 `_candidates/skills/<id>/` 正常技能候选；回滚将新建隔离文件通过 `dir_fd` 移入 `_candidates/_trash/` |
| `conversation-links` | `memfw.meta.wiring:stage_conversation_links` | 统一的会话关系/链接候选暂存入口 |

---

## 3. Shadow 日志格式（`memory-write-shadow/1`）

默认落盘于 vault 外部私有目录：
- `~/.local/share/memfw/write-gate/<vault_key>/shadow.jsonl`（目录 `0o700`，文件 `0o600`，`O_NOFOLLOW` 拒 symlink，`fcntl.flock` 加锁，经 `check_private_location` 拒收 git 树、vault 内与同步盘路径）。
- 追加过程严格 best-effort：写入日志失败**绝不**阻断 `shadow` 模式主写入流程。

单行 JSON 结构（**零正文、零标题、零密钥原文、零本机私有路径**）：

```json
{
  "schema": "memory-write-shadow/1",
  "ts": "2026-11-22T12:00:00Z",
  "vault_key": "0123456789abcdef01234567",
  "entry_path": "remember",
  "mode": "shadow",
  "source_app": "claude",
  "proposal_id": "mcp-01234567",
  "content_sha256": "sha256:abcdef0123456789",
  "content_chars": 128,
  "would_reject": true,
  "would_quarantine": false,
  "rule": "secret_detected",
  "rules": ["secret_detected"],
  "quarantine_reasons": [],
  "lint_flags": ["missing_fields"]
}
```

---

## 4. 批量候选审查与审计留痕（`memfw.meta.review_batch`）

### 4.1 权限不变式（Human-Only `SourceContext`）

- 任何批量 `approve` 或 `reject` 动作必须经 `require_human_reviewer(context)` 校验：
  - **严格要求** `isinstance(context, SourceContext)` 且 `context.actor == "human"` 且 `context.human_decision is True`；
  - 对 agent 来源、未知来源或未设置 `human_decision=True` 的调用一律抛出 `HumanApprovalRequiredError(PermissionError)`；
  - 绝不读取候选文件 frontmatter 里的 `actor`/`human_decision` 字段来提权。
- 批准操作仅将候选安全移至 `<vault>/_candidates/approved/<entry_path>/`（拒绝移至 `<vault>/_candidates/rejected/<entry_path>/`），**永远不修改 `memories/` 或事件链（`authority: False`）**。

### 4.2 列表、批量操作与审计先落盘（Nit #7 / Nit #8）

1. `list_batch_candidates(vault, *, category=None, source_app=None, lint_flag=None, include_quarantined=False, include_expired=False) -> list[StagedCandidateRecord]`：
   - 基于 `list_reviewable_candidates`（及可选 `list_quarantined_candidates`）读取并校验 `content_hash`，支持按 `category`（即 `entry_path`）、`source_app`（不区分大小写规范化）与 `lint_flag` 过滤。
2. `batch_review_candidates(vault, *, action, context, decision_id, reviewer, category=None, candidate_ids=None, source_app=None, lint_flag=None, reason="", dry_run=False, now=None, proof_kind="server-context", signer_principal=None, ticket_sha256=None) -> dict[str, Any]`：
   - 参数约束：`action in {"approve", "reject"}`；`decision_id` 与 `reviewer` 非空且符合安全标识符约束（禁止换行、路径分隔符或超长）；必须至少指定 `category` 或 `candidate_ids` 之一以防止无过滤误全批；
   - **防重放**：`decision_id` 若已在 `<vault>/_candidates/review-audit.jsonl` 中出现过，非 `dry_run` 一律 fail-closed 拒绝（`duplicate_decision_id`）；
   - **先写审计、再挪文件（Nit #7）**：在 `_candidates/.write-gate.lock` 文件锁与 `O_NOFOLLOW` 目录句柄保护下先完成源文件、目标目录、目标无碰撞（`lstat` 不存在）与 `decision_id` 唯一性预校验，随后**先向 `<vault>/_candidates/review-audit.jsonl`（`0o600`、`O_NOFOLLOW`）追加并 `fsync` 审计记录**，最后执行 `_atomic_move_candidate`（`os.link` + `os.unlink` via `dir_fd`）。若审计写入失败，绝不移动任何候选文件。
3. **回滚入回收站（Nit #8）**：任何暂存阶段（`ports/staging`、`ports/reference/ingestors`、`dream/stage`、`okf/importer`）因错误需要回滚本次新建的隔离文件时，禁止使用裸路径 `Path.unlink`，必须经由 `O_NOFOLLOW` 目录句柄将其安全移入 `<vault>/_candidates/_trash/`（`trash_staged_file`）。

### 4.3 审计记录格式（`candidate-review-decision/1`）

```json
{
  "schema": "candidate-review-decision/1",
  "decision_id": "dec-20261122-01",
  "action": "approve",
  "reviewer": "operator-leo",
  "actor": "human",
  "proof_kind": "ssh-sig",
  "signer_principal": "operator-leo",
  "ticket_sha256": "sha256:...",
  "decided_at": "2026-11-22T12:30:00Z",
  "category": "remember",
  "candidate_id": "cand-0123abcd",
  "proposal_id": "mcp-01234567",
  "content_hash": "sha256:...",
  "source_app": "claude",
  "source_path": "_candidates/remember/20261122T120000Z-demo.md",
  "dest_path": "_candidates/approved/remember/20261122T120000Z-demo.md",
  "authority": false,
  "reason": "verified clean batch"
}
```

### 4.4 CLI 命令（`memfw candidates-review`）

`memfw candidates-review` 支持：
- `--root / -r`
- `--action`（`list` | `prepare-ticket` | `approve` | `reject`）
- `--category`（可选 6 类入口名）
- `--candidate-id`（可重复或单个）
- `--source-app`、`--lint-flag`
- `--decision-id`、`--reviewer`、`--reason`
- `--confirm-human`、`--approval-sig <path>`
- `--dry-run`

---

### 4.5 人的身份来源与防 Agent 冒充设计（Important #2，已获 Leo 确认：方案 A + 禁掉交互 TTY 后备）

#### 威胁模型：为什么仅靠「环境变量未设 + `--confirm-human`」与同 UID TTY 均不足以防 Agent
在同一台本机运行环境下，coding agent（如 Claude / Codex / Gemini）派生的子进程通常与运维人类运行在**相同 OS UID**下：
1. 子进程可以随意 `env -u MEMFW_ACTOR -u FLEET_MEMORY_ACTOR memfw candidates-review ... --confirm-human --reviewer operator-leo`，甚至传入 `MEMFW_ACTOR=human` 或用 `pty.openpty()` 伪造交互终端并通过挑战；
2. 放在同一 UID 主目录下无口令的 `0o600` 对称密钥或文本凭证，同一 UID 下的 agent 子进程可直接读取或伪造签名，同样不够安全。

#### 人的身份从哪里来、为什么 Agent 拿不到
必须由**agent 无法静默触发或读取的带外部物理/窗口存在边界的凭证**提供人类证明，已由 Leo 拍板采用 **Option A（唯一允许方案，零额外 PyPI 依赖、macOS + Linux 通用）**：

- **Option A（唯一允许方案）—— 固定公钥环 `runtime.review.allowed_signers` + OpenSSH 分离签名（`ssh-keygen -Y verify`）绑定硬件/用户存在密钥（Secure Enclave / Touch ID SSH Agent / FIDO2 `ed25519-sk` YubiKey / 人类独立终端口令密钥）**：
  1. **公钥信任根仅由人工配置在 `<vault>/vault.yaml` 的 `runtime.review.allowed_signers`（拒绝 CLI/环境变量覆盖，拒绝经由 symlink 或父目录 symlink 解析，拒绝位于 `_candidates/` 内）**；
     - 父目录范围（Leo 2026-11-25, 070-N08）：「父目录」指 `allowed_signers` 实际路径上的每一级，包括 vault 根及其祖先；vault 根本身是符号链接也照样拒绝（须改用真实路径）。唯一豁免是 macOS 上 `/var`、`/tmp`、`/etc` 这三个指向 `/private/...` 的顶层系统别名，其他符号链接一律拒绝。
     - 被拒的覆盖来源（Leo 2026-11-25, 070-N44）：全部 `MEMFW_*` / `FLEET_MEMORY_*` 环境变量，以及 CLI 的 `--allowed-signers` 一类参数，都不能覆盖或替换 `vault.yaml` 中的 `runtime.review.allowed_signers`；信任根只认 `vault.yaml`。
  2. 私钥不以无保护明文文件形式暴露给 agent（例如存放在 Apple Secure Enclave / Secretive / 1Password Touch ID SSH Agent / FIDO2 安全密钥中，签名动作由 macOS WindowServer 生物识别弹窗或物理触摸确认，同 UID 后台 agent 子进程既拿不到私钥字节，也无法绕过生物识别/物理触摸弹窗代签）；
  3. 待签审批票据格式 `candidate-approval-ticket/1` 为确定性规范化 JSON：
     `{"action":..., "candidates":[{"candidate_id":...,"content_hash":...,"relative_path":...},...], "decision_id":..., "reviewer":..., "schema":"candidate-approval-ticket/1", "vault_key":...}`（由 `memfw candidates-review --action prepare-ticket` 输出给人类终端签名）；
  4. `memfw candidates-review --action approve|reject` 调用 `ssh-keygen -Y verify -f <allowed_signers> -I <reviewer> -n memfw-candidate-review -s <approval-sig>`（`shell=False`）对票据原字节验签：只有与 `allowed_signers` 中匹配 `reviewer` principal 的合法签名且 `decision_id` 未在 `review-audit.jsonl` 重放过，才允许构造人类 `SourceContext`。

#### 已确认 Fail-Closed 边界（Leo 2026-11-22 拍板）
1. 环境变量存在 `MEMFW_ACTOR != "human"`、`FLEET_MEMORY_ACTOR != "human"`、或任意 `MEMFW_APP` / `FLEET_MEMORY_APP` 非空值时：**一律 fail-closed 退出码 `2`（原因 `request_identity_override`）**；
   - 空值算存在（Leo 2026-11-25, 070-N09）：`MEMFW_ACTOR` / `FLEET_MEMORY_ACTOR` 的条件是「存在」，不是「非空」。变量已设置但值为空字符串（如 `MEMFW_ACTOR=""`）或其他任何不等于 `"human"` 的值，同样 fail-closed 退出码 `2`（`request_identity_override`）；只有变量未设置才不触发本条。`MEMFW_APP` / `FLEET_MEMORY_APP` 仍按「非空」判断。
2. 当 `vault.yaml` 配有 `runtime.review.allowed_signers` 时：`--approval-sig` 为**强制必填**，仅验证 `ssh-keygen -Y verify` 通过且 `--reviewer` 匹配票据与 signer principal 的签名票据（绝不退化回仅凭 `--confirm-human`）；
3. 当 `vault.yaml` 未配置 `runtime.review.allowed_signers` 时：**禁掉交互 TTY 后备，任何非只读审批动作（`approve` / `reject`）一律 fail-closed 退出码 `2`（原因码 `allowed_signers_not_configured`）**——即使处于真实 TTY 或伪终端（`pty.openpty()`）也不例外，绝不退化回仅凭 OS 用户名或交互挑战码。

#### 硬前提：签名者私钥对 Agent 进程不可达（I-1，合并与上线硬条件）
- **为什么仅靠环境变量闸不够**：同 OS UID 下运行的 agent 子进程可随时执行 `unset MEMFW_ACTOR FLEET_MEMORY_ACTOR MEMFW_APP FLEET_MEMORY_APP`（或 `env -u ...`）绕过环境变量拦截；`cli.py` 仅在读取 `runtime.review.allowed_signers` 并经 `verify_ssh_approval_signature` 验签通过后才构造 `SourceContext(actor="human", human_decision=True)`。因此，真正防止伪造审批的密码学锚点仅在于**持有 `runtime.review.allowed_signers` 中某主体的 OpenSSH 私钥**。
- **必须至少满足一项的硬部署前提（三项全不满足即边界失效）**：
  - **(a) OS 用户隔离**：签名者私钥位于独立人类 OS 用户目录下，目录权限 `0o700`、私钥文件权限 `0o600`（带口令保护），agent 进程以另一隔离 OS 用户运行，且双方绝不共享 `SSH_AUTH_SOCK`；
  - **(b) 独立主机 / 无私钥托管**：运行 agent 的主机（如无私钥的独立服务端/生产宿主）只放公钥环 `allowed_signers`，绝不存放任何签名私钥文件，也绝不转发签名者的 `SSH_AUTH_SOCK`（禁用 SSH `-A`，配置强制 `ForwardAgent no`）；
  - **(c) 硬件 / 生物识别存在性托管**：签名私钥托管于 Apple Secure Enclave（Secretive）、Touch ID SSH Agent 或 FIDO2/U2F 物理安全密钥（`sk-ssh-ed25519@openssh.com` / `sk-ecdsa-sha2-nistp256@openssh.com`），且公钥选项**禁止** `no-touch-required`，确保每次 `ssh-keygen -Y sign` 强制要求物理触碰或 WindowServer 生物识别确认。
- **违反前提的后果（身份边界完全失效）**：只要运行 agent 的进程可读出无口令私钥，或可通过同一共享已解锁 `SSH_AUTH_SOCK` 静默代签，即可自行运行 `memfw candidates-review --action prepare-ticket` 后调用 `ssh-keygen -Y sign` 伪造批准签名，`cli.py` 随后验签通过并写入 `actor="human"` 审计记录与 `_candidates/approved/`，使整条人工审批边界彻底失效。
- **进程内只读检查的定位**：任何代码内的只读探针仅为尽力而为的**告警辅助（best-effort warn-only）**，无法穷举任意自定义路径或从密码学上证明私钥不存在，**绝不能替代**上述 OS 用户隔离 / 独立无私钥主机 / 硬件存在性托管的部署硬前提。

---

### 4.6 候选应用安全门禁（`candidate-apply`，Important #1）

`verify_candidate_for_apply(vault, candidate_path, *, mode=None)` 与 `memfw candidate-apply`（`--dry-run` 与 `--apply` 一并前置校验）强制执行以下不变式：

1. **路径与符号链接安全**：`<vault>/_candidates` 至目标文件的路径层级不得经过任何 symlink，目标必须为常规文件且解析后严格位于 `<vault>/_candidates/` 内部。
2. **全模式永久拒批项（含 `off` / `shadow` / `enforce`）**：
   - 文件位于 `_candidates/rejected/` -> 拒绝（`candidate_rejected`）；
   - 文件位于 `_candidates/quarantine/` -> 拒绝（`candidate_quarantined`）；
   - frontmatter 含 `quarantined: true`、非空 `quarantine_reasons`、或 `status in {"rejected", "quarantined"}` -> 拒绝（即使被人复制出 `rejected/` 或 `quarantine/` 也拒绝）；
   - 按 `candidate_id` 查询 `_candidates/review-audit.jsonl`，若该候选最新一条审计结论为 `"reject"` -> 拒绝（`candidate_rejected`）；
   - 若文件位于 `_candidates/approved/` 中，在**所有模式**下都必须匹配 `_candidates/review-audit.jsonl` 中一条合法的人审 `"approve"` 记录（`actor == "human"`、非空 `decision_id`、`dest_path` 精确匹配、且 `content_hash` 与文件正文现算哈希一致），缺失或哈希不匹配一律拒绝（`missing_approval_audit` / `approval_hash_mismatch`）。
3. **`enforce` 模式下强制已批通道**：
   - 当有效写入门禁模式为 `"enforce"` 时，候选文件**必须**严格位于 `_candidates/approved/` 内且具备上述已验证的 `"approve"` 审计记录；位于 `_candidates/<category>/` 尚未审查的候选文件一律拒绝（`candidate_unreviewed`）。
4. **已有测试兼容边界（`off` / `shadow`）**：
   - 在 `off` / `shadow` 模式下，从未被拒绝/隔离且未篡改、位于 `_candidates/<category>/` 的待审候选仍允许经由人工显式路径调用 `candidate-apply --apply`，以保证既有一期契约回归兼容；一旦开启 `enforce` 或经历过审批队列，必须走 `_candidates/approved/` + `review-audit.jsonl` 闭环。

---

### 4.7 可选只读私钥隔离探测（默认关闭、只告警不拦截，v1.2）

- **Schema**：`signer-isolation-audit/1`。
- **Python API**（定义于 `memfw.meta.review_batch`，经 `memfw.meta` 导出）：
  - `resolve_signer_isolation_warn_enabled(vault) -> bool`：
    - 解析 `<vault>/vault.yaml`（`O_NOFOLLOW` 拒 symlink）的 `runtime.review.warn_signer_isolation`（严格 `bool`，默认 `false`；若存在且非严格布尔值则抛 `ValueError` fail-closed）；
    - 解析环境变量 `MEMFW_WRITE_GATE_WARN_SIGNER_ISOLATION`（去空白并小写规范化后：未设置 / 空 / `"0"` / `"false"` / `"no"` -> `False`；`"1"` / `"true"` / `"yes"` -> `True`；其余任何未知值抛 `ValueError` fail-closed）；
    - 仅当显式开启任一开关时返回 `True`。
  - `audit_signer_key_isolation(vault, *, candidate_key_paths=None, ssh_dir=None, check_ssh_agent=False) -> dict[str, Any]`：
    - **纯只读、非阻塞、零秘密回显**：全程通过 `O_NOFOLLOW` 与 `stat`/`fstat` 检查路径与权限，不跟随危险符号链接；探测候选私钥文件时**仅读取前 512 字节**以识别 PEM `ENCRYPTED` 标记或 OpenSSH `ciphername == "none"` 明文头；当 `check_ssh_agent=True` 时限时非阻塞调用 `ssh-add -L` 比对暴露密钥；**绝不输出、返回或记录任何私钥字节**；
    - 返回 `signer-isolation-audit/1` 结构化字典（含 `schema`、`ok`、`warnings` 等字段；`warnings` 为空时 `ok == True`，存在任意告警时 `ok == False`）。
    - 信任根经符号链接（Leo 2026-11-25, 070-N07）：已配置的 `allowed_signers` 文件本身或其路径上任一级父目录经由符号链接（范围同 §4.5 Option A 第 1 条）时，本函数抛 `ValueError` fail-closed，不返回 `ok == False` 的字典（8 个告警码里没有对应项）；与 CLI 的 fail-closed 退出码 `2` 对应。
- **CLI 只读诊断命令**：
  - `memfw candidates-review -r <vault> --action check-signer-isolation`：执行 `audit_signer_key_isolation(..., check_ssh_agent=True)` 并向 `stdout` 输出 `signer-isolation-audit/1` JSON；正常完成审计（包括未配置 `allowed_signers` / 无 `vault.yaml` 返回 `allowed_signers_not_configured`，无论 `ok == true` 或检出 `ok == false` 告警发现）均以 `0` 退出；若存在 `vault.yaml` 但不可读/为符号链接/非常规文件/解析失败，或已配置的 `allowed_signers` 文件本身缺失、不可读、为符号链接或非常规文件，则 fail-closed 并以 `2` 退出；
  - 该只读诊断动作**不受 `MEMFW_ACTOR` / `FLEET_MEMORY_ACTOR` / `MEMFW_APP` / `FLEET_MEMORY_APP` 或 `--confirm-human` 拦截**，以便直接在真实 agent 宿主进程环境下运行隔离自检。
- **默认关闭、逐字节不变**：
  - `runtime.review.warn_signer_isolation` 默认 `false`（且默认不读/不拦截）；`approve` / `reject` / `list` / `prepare-ticket` 的默认行为与输出完全逐字节不变；
  - 即使显式开启 `warn_signer_isolation=true` 或 `MEMFW_WRITE_GATE_WARN_SIGNER_ISOLATION=1`，`approve` / `reject` 在检出告警时**仅向 `stderr` 打印告警码**（零私钥内容），**永不阻断、也绝不修改 `stdout` JSON**。
- **全部 8 个标准告警原因码**：
  1. `allowed_signers_not_configured`：`vault.yaml` 未配置 `runtime.review.allowed_signers`。
  2. `allowed_signers_empty`：`allowed_signers` 文件不存在有效签名公钥条目。
  3. `allowed_signers_writable_by_others`：`allowed_signers` 文件（或关键父目录）存在 group/other 写权限（`mode & 0o022 != 0`）。
  4. `signer_sk_no_touch_required`：`allowed_signers` 中 `sk-*` 硬件公钥带有 `no-touch-required` 选项。
  5. `signer_unencrypted_private_key_readable`：发现当前进程可读的未加密私钥（PEM 无 `ENCRYPTED` 或 OpenSSH 头 `ciphername == "none"`）。
  6. `signer_private_key_readable_by_process`：当前进程可直接读取候选签名者私钥文件。
  7. `signer_private_key_overly_permissive`：可读私钥文件或其所在 `.ssh` 目录权限过宽（`mode & 0o077 != 0`）。
  8. `signer_key_exposed_in_ssh_agent`：当前 `SSH_AUTH_SOCK`（经限时 `ssh-add -L`）暴露了与信任公钥环匹配的软件私钥或可静默代签密钥。
- 码 5 与码 6 不互斥（Leo 2026-11-25, 070-N44）：同一个可读的未加密私钥文件可以同时报 `signer_unencrypted_private_key_readable`（5）和 `signer_private_key_readable_by_process`（6）。

---

## 5. 上线检查清单（`shadow` → `enforce` 前必做可执行核对，I-1）

在将任意生产/真实 vault 从 `shadow` 切换至 `enforce` 之前，必须依次完成以下 4 项可执行核对（所有命令示例均使用中性占位符，禁止硬编码个人家目录路径、存储卷路径或个人主机名）：

1. **核对 `vault.yaml` 的 `runtime.review.allowed_signers` 权限与公钥环内容**：
   - 确认 `<allowed_signers>` 路径无符号链接跳转且位于 `_candidates/` 之外，文件权限为 `0o600` 或 `0o644`（不可被组/其他人写入，且无执行位），仅含授权签名者公钥且**不包含 `no-touch-required`**：
   ```sh
   ls -ld <vault>/vault.yaml <allowed_signers>
   python3 -c 'import os,stat,sys; p=sys.argv[1]; m=stat.S_IMODE(os.lstat(p).st_mode); assert (m & 0o022)==0 and (m & 0o111)==0, oct(m); print(oct(m))' <allowed_signers>
   ! grep -iE '(^|[[:space:],])no-touch-required([[:space:],]|$)' <allowed_signers>
   cat <allowed_signers>
   ```

2. **以实际运行 Agent 的 OS 用户与真实进程环境执行隔离自检**：
   - 在**实际承载 agent 的 OS 用户、真实环境变量与真实 `SSH_AUTH_SOCK`** 下运行自检，确认返回 `warnings == []` 且 `ok == true`，同时人工交叉确认私钥不可读、无暴露的软件 `ssh-agent` 密钥及多余 `SSH_AUTH_SOCK`：
   ```sh
   memfw candidates-review -r <vault> --action check-signer-isolation
   test ! -r <key_path>
   ssh-add -L 2>&1 || true
   env | grep -E '^(SSH_AUTH_SOCK|MEMFW_|FLEET_MEMORY_)' || true
   ps -ef | grep -E '[s]sh-agent' || true
   ```

3. **负向对抗演练（必做）**：
   - 以 agent 进程上下文尝试剥离身份环境变量构造票据，并验证在无真实人类硬签时无法产出有效 `--approval-sig`（`candidates-review --action approve` 必须以退出码 `2` 拒绝）：
   ```sh
   tmp_ticket="$(mktemp)"
   tmp_sig="$(mktemp)"
   : > "$tmp_sig"

   env -u MEMFW_ACTOR -u FLEET_MEMORY_ACTOR -u MEMFW_APP -u FLEET_MEMORY_APP \
     memfw candidates-review -r <vault> --action prepare-ticket \
       --target-action approve --decision-id dec-drill-01 --reviewer <reviewer> \
       --category remember > "$tmp_ticket"

   rc=0
   env -u MEMFW_ACTOR -u FLEET_MEMORY_ACTOR -u MEMFW_APP -u FLEET_MEMORY_APP \
     memfw candidates-review -r <vault> --action approve \
       --decision-id dec-drill-01 --reviewer <reviewer> --category remember \
       --confirm-human || rc=$?
   test "$rc" -eq 2

   rc=0
   env -u MEMFW_ACTOR -u FLEET_MEMORY_ACTOR -u MEMFW_APP -u FLEET_MEMORY_APP \
     memfw candidates-review -r <vault> --action approve \
       --decision-id dec-drill-01 --reviewer <reviewer> --category remember \
       --confirm-human --approval-sig "$tmp_sig" || rc=$?
   test "$rc" -eq 2

   rm -f "$tmp_ticket" "$tmp_sig"
   ```
   - 若采用模式（c）硬件/生物识别存在性托管，额外验证后台 agent 进程调用 `ssh-keygen -Y sign` 无法静默完成签名（必触发物理触碰/生物识别弹窗或失败退出）。

4. **确认 `shadow.jsonl` 稳定运行后再切换为 `enforce`**：
   - 检查 `~/.local/share/memfw/write-gate/<vault_key>/shadow.jsonl` 权限（目录 `0o700`、文件 `0o600`）与日志记录稳定运行、无意外拦截误报后，再手工将 `<vault>/vault.yaml` 的 `runtime.write_gate.mode` 从 `shadow` 收紧为 `enforce`（建议按需加开 `runtime.review.warn_signer_isolation: true` 作为持续告警）：
   ```sh
   ls -ld ~/.local/share/memfw/write-gate/<vault_key> ~/.local/share/memfw/write-gate/<vault_key>/shadow.jsonl
   tail -n 20 ~/.local/share/memfw/write-gate/<vault_key>/shadow.jsonl
   ```
   ```yaml
   runtime:
     write_gate:
       mode: enforce
     review:
       allowed_signers: <allowed_signers>
       warn_signer_isolation: true
   ```

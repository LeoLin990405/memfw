# 记忆写入门禁接线与批量候选审查契约 v1 (`write-gate-wiring-v1`, M9)

状态：规范。实现必须遵守本契约，不得反过来改契约迁就代码。

本契约定义 **将确定性写入门禁（`memfw.meta.write_gate` / `memfw.meta.staging`）接入 6 条真实写入路径**，以及 **人审唯一权限的批量候选审查与审计留痕（`memfw.meta.review_batch`）**。

> **显式安全边界**：
> 1. 模式开关默认必须为 `off`，绝不私自修改任何本机 agent 配置、MCP 启动参数或线上 `vault.yaml`；
> 2. 任何写入路径通过门禁后 `authority` 恒为 `False`，绝不绕过人类审查直接写入权威 `memories/`；
> 3. 批量审查批准/拒绝仅认服务端构造的 `SourceContext(actor="human", human_decision=True)`，任何 agent 请求或伪造 frontmatter 一律拒批。

---

## 1. 模式开关与优先级（`off` / `shadow` / `enforce`）

固定三种模式（`WriteGateMode = Literal["off", "shadow", "enforce"]`），默认值严格为 **`off`**：

| 模式 | 检查执行 | shadow 日志 | 隔离/拒收效力 | 默认状态 |
|---|---|---|---|---|
| `off` | 不调用规则与秘密扫描 | 不写 | 无拦截（保持原有行为零回归） | **默认** |
| `shadow` | 完整调用 `WriteGate`（含配额、秘密、认识论、身份覆盖、lint 标记） | 尽力追加无正文事件 `memory-write-shadow/1` | 不拦截、不进隔离区（始终 `allowed=True`） | 关闭 |
| `enforce` | 完整调用 `WriteGate` | 不强制写（可配同日志或直接执行门禁） | 硬拒项抛出 `WriteGateRejectedError`；隔离项按契约落隔离区/标记 | 关闭 |

优先级顺序（由高到低）：
1. 调用方显式传入参数 `mode`（非 `None`）；
2. 环境变量 `MEMFW_WRITE_GATE_MODE`（去除首尾空白、转小写）；
3. `vault.yaml` 的 `runtime.write_gate.mode`；
4. 默认 `"off"`。

**Fail-Closed 约束**：任何非空未知模式字符串（env、YAML 或显式参数，如 `"strict"`、`"1"`、非字符串）**一律抛出 `ValueError`**，绝不静默降级为 `"off"`。

---

## 2. 端口抽象与 6 条写入入口接线

### 2.1 分层端口（零 `L3 -> L3` 横向耦合）

为维持 `tests/test_architecture_layers.py` 分层约束（`L3` 能力模块不得相互直接导入、`memfw.ports` 仅用 Python 标准库）：
- `src/memfw/ports/write_gate.py`（`L0-ports`，纯标准库）定义：
  - `WriteGateMode = Literal["off", "shadow", "enforce"]`
  - `WriteGateOutcome`（不可变结果：`mode`, `allowed`, `would_reject`, `would_quarantine`, `rejected`, `quarantined`, `rule`, `rules`, `quarantine_reasons`, `lint_flags`, `reason`, `staged_path`）
  - `WriteGateRejectedError(ValueError)`（携带 `outcome` 与固定 `rule`）
  - `WriteGateHook`（`Protocol`：`check_write(vault, *, entry_path, content, title=..., ...) -> WriteGateOutcome`）
- `src/memfw/meta/wiring.py`（`L3-capability`）实现 `MetaWriteGateHook(WriteGateHook)`，由 `L4-runtime`（`memfw.runtime`）与 `L5-interface`（`cli.py`、`dream/cli.py`、`experience/cli.py`、`capture/cli.py`）组装注入。

### 2.2 六条真实入口路径清单

覆盖 `ENTRY_PATHS = ("remember", "propose", "import", "candidates", "dream", "conversation-links")` 全部 6 条路径：

| `entry_path` | 真实代码入口与注入点 | 行为说明 |
|---|---|---|
| `remember` | `memfw.runtime.memories:stage_remember` & `Runtime.remember` | `shadow` 记日志放行；`enforce` 拒绝时抛 `WriteGateRejectedError`，隔离时通过 `stage_write` 落 `_candidates/quarantine/` |
| `propose` | `memfw.experience.candidate:stage_candidate`（CLI `memfw experience` 注入）& `memfw.cli:record_proposal` | 注入 `write_gate_hook`；`enforce` 拒绝前不写 `_candidates/experience/` 或提案事件 |
| `import` | `memfw.okf.importer:import_okf`（CLI `memfw okf import` 注入） | 每篇待暂存概念经 `write_gate_hook` 评估；`enforce` 硬拒转 `OkfImportError` 整包拒收 |
| `candidates` | `memfw.ports.staging:stage_candidates` & `memfw.capture:CaptureSession._stage_candidate`（`capture/cli` 注入） | 评估每条 `IngestItem` / `CaptureCandidate` |
| `dream` | `memfw.dream.run:run_dream` / `stage.py`（`dream/cli` & `runtime/dreams` 注入） | 对合成概念候选评估后暂存 |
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

### 4.2 列表与批量操作函数

1. `list_batch_candidates(vault, *, category=None, source_app=None, lint_flag=None, include_quarantined=False, include_expired=False) -> list[StagedCandidateRecord]`：
   - 基于 `list_reviewable_candidates`（及可选 `list_quarantined_candidates`）读取并校验 `content_hash`，支持按 `category`（即 `entry_path`）、`source_app`（不区分大小写规范化）与 `lint_flag` 过滤。
2. `batch_review_candidates(vault, *, action, context, decision_id, reviewer, category=None, candidate_ids=None, source_app=None, lint_flag=None, reason="", dry_run=False, now=None) -> dict[str, Any]`：
   - 参数约束：`action in {"approve", "reject"}`；`decision_id` 与 `reviewer` 非空且符合安全标识符约束（禁止换行、路径分隔符或超长）；必须至少指定 `category` 或 `candidate_ids` 之一以防止无过滤误全批；
   - 在 `_candidates/.write-gate.lock` 文件锁与 `O_NOFOLLOW` 目录句柄保护下校验源文件仍在 vault `_candidates/` 内、无 symlink、目标无覆盖冲突后原子移动，并将审计行追加到 `<vault>/_candidates/review-audit.jsonl`（`0o600`、`O_NOFOLLOW`、`read_review_audit` 同拒 symlink）。

### 4.3 审计记录格式（`candidate-review-decision/1`）

```json
{
  "schema": "candidate-review-decision/1",
  "decision_id": "dec-20261122-01",
  "action": "approve",
  "reviewer": "operator-leo",
  "actor": "human",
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
- `--action`（`list` | `approve` | `reject`）
- `--category`（可选 6 类入口名）
- `--candidate-id`（可重复或单个）
- `--source-app`、`--lint-flag`
- `--decision-id`、`--reviewer`、`--reason`
- `--confirm-human`（未带此确认标志或服务端 `MEMFW_ACTOR`/`FLEET_MEMORY_ACTOR` 明确为非 `human` 如 `agent` 时，批准与拒绝一律 fail-closed 退出码 `2`）
- `--dry-run`

# Changelog — memfw-adapter-ocr-ingest

本包（以及它依赖的 `memfw-mcp-stdio`）属于 change `add-ocr-note-ingest`，目标版本 memfw 0.8.2，尚未发布。

## [0.1.0] — 未发布

### Fixed（0.8.2 整合修复 int082b，r3 复审 N-a / N-b / N-c）

- N-a：中断恢复的「已提交」分支先核对磁盘：目标笔记和 sidecar 都存在，且 sha256 分别等于标记里的 `note_sha256`、`sidecar_sha256`，才只做收尾；否则以 `publish_conflict` 停下、不写任何东西。以前只看账本，伪造标记加伪造 approved 记录，再让合法待审候选读不了，approve 会报 approved、什么都没写、还把候选目录 rmtree 掉。已提交时候选读不了（例如提交后删除候选目录时被杀），候选目录改为移进 `_trash/<id>-<UTC>`，不再直接删除。
- N-b：`test_mj_in_process_undo_itself_fails` 增加断言：发布未完成时 catalog 列出的 privacy 不比新旧两版中更严的那个松。回滚跳过过渡 sidecar 的变异下，它在 `rollback_after_interim` 组也会变红。
- N-c：README「发布中断后卡住时的人工处理」改写：恢复旧版时不再原样复制 `.old-meta`，改为核对后按笔记 frontmatter 设置 sidecar，privacy 只能更严不能更松；移走的备份含私有正文，存放位置设为 0700，不要同步或共享。

### Fixed（r3 修复轮，审计 claude-082-audit-ocr-r2）

- I-A：中断恢复判断「已提交」时，只看发布标记写入之后追加的账本记录（标记记下的 `ledger_count_before` 之后）。以前扫整个账本：同一文件 `add --force` 得到逐字节相同的笔记，重审批被杀后，账本里上一次的 approved 记录会被当成这次的提交，重试谎报成功、不追加账本、附带文件停在过渡的 `local-private`、跳过 Q-A10。v2 标记缺这个条数，或账本条数比它少（账本被改写过），以 `publish_conflict` 停下、不写任何东西。
- M-c：新建发布（目标原先没有笔记、也没有附带文件）不再先装过渡附带文件，改为先链笔记、再装最终附带文件；回滚新建发布时先删附带文件、再删笔记。没有附带文件的笔记由 catalog 按 `local-private` 处理，所以隐私不变式照样成立；而「有附带文件、没有笔记」会让整个 vault 的 `memfw catalog build` 报 `unknown_note_sidecar`，这种状态不再出现。没改 `src/memfw`。
- M-d：提交点之后删除候选目录（rmtree）时被杀，留下半删的候选目录。以前恢复先校验候选，于是 approve 永远报 `invalid_candidate`、reject 永远报 `publish_in_progress`。现在恢复先看账本：已提交的容忍读不了的候选目录，直接收尾；未提交时候选读不了仍然停下、不写任何东西。
- M-f：过渡附带文件就是最终附带文件时（候选 privacy 为 `local-private`、目标已存在），暂存的 `.tmp-meta-<id>-*` 改为在装过渡文件后立刻删除，这时标记还在；以前要等到删标记之后才删，中间被杀会永久遗留。
- M-j：补了两条用例：进程内就地回滚本身失败（标记和备份保留、catalog 不更松、list 告警、reject 拒绝、下一次 approve 完成），以及 reject 拿到锁后再查一次标记。行为在 r2 上已经正确，用例在对应代码被改坏时变红。

### Fixed（r2 修复轮，审计 claude-082-audit-ocr）

- I-1：approve 在笔记、附带文件有任何改动之前写发布标记 `.publish-<id>.json`（未完成），并把旧笔记、旧附带文件备份在候选根。顺序是：标记 → 备份 → `local-private` 过渡附带文件 → 笔记 → 最终附带文件 → 账本（提交点）→ 移走候选 → 删备份 → 删标记。进程在任何一步被杀，catalog 都不会把笔记按比新旧版本更松的 privacy 列出。下一次 approve 已提交的只收尾；未提交的先对发布前状态做 Q-A10 检查，恢复成发布前的字节，再完整重新发布；对不上的字节仍以 `publish_conflict` 停下、不写任何东西。
- I-2：候选有未完成的发布时，reject 以 `error: publish_in_progress`（退出码 1）拒绝，不写任何东西。
- M-1：候选 id 必须等于 frontmatter `source_sha256` 的前 16 位，否则 `invalid_candidate`；凡是替换已有笔记，结果都带 `replaces`；中断恢复也先做 Q-A10 检查。
- M-2：README 第 1 步去掉 `--no-deps`，在干净的 py3.11 venv 里能装上并运行。
- M-5：`--job-timeout`、`--poll-seconds` 超过 `threading.TIMEOUT_MAX` 报 `invalid_config`（退出码 2）；超出 64 位的 JSON-RPC 错误码不写进错误行；超过 64 位数字的 JSON 整数解码为 null，不再让整条回包被当成噪声丢掉。
- M-6：`pdf_info` 缺 `words_per_page` 报 `bad_tool_result`，不再回退到 `recommendation`。
- M-7：`--server-command` 之后的参数原样交给服务，包括字面的 `--`。

### Known issues（本轮没修，待规划方裁定或后续处理）

- 审计 M-10：`publish_in_progress`、I-1 的恢复流程和信任边界已由规格维护方写进 spec（12-08）；`source_changed`、`file_not_found`、`unreadable_file` 等原因词是否都进了 spec 的原因词列表，以规格维护方为准。
- **信任边界（审计 M-1 残留、r2 审计 M-a、M-b）：备份和标记都可能被伪造，所以人执行 approve 是唯一的信任依据。** 候选根里的候选、账本、发布标记 `.publish-<id>.json` 和备份 `.publish-<id>.old-note` / `.old-meta` 都可以被能写候选根的 agent 改写。approve 只核对它们彼此是否自洽，防不住这样的 agent：
  - M-a：伪造旧附带文件备份（例如写成 `privacy: public`）并改标记里的哈希，恢复时会把它装回 vault；之后若正常发布失败再 reject，这份伪造的附带文件会留下，catalog 可能把 local-private 正文按 public 列出。
  - M-b：伪造标记写 `target_existed_before=true` 并配上伪造备份，可以把人改过的笔记「洗白」进账本（`target_existed_before=false` 的变体会报 `target_modified`）。
  - 直接伪造账本记录同样可以（r2 审计已记）。
  - 能写候选根的 agent 本来也能直接写 notes 根和 vault，这不是新增的权限。所以人在执行 approve 之前应当自己看过候选内容和目标路径；approve 输出的 `approved` 只说明这些自洽检查通过，不证明候选根没被动过。
- I-1 的一个边界情况：一条路径以前被批准过，之后笔记被人删掉，又有新的发布落到同一路径并在提交点前中断。这时恢复按「人改过」处理，以 `target_modified` 停下；人删掉这份半发布的笔记后，再跑 approve 即可。
- 一个发布在提交点前中断后，如果人想改成拒绝，只能先跑 approve 完成发布，再手动处理；reject 只拒绝，不回滚。
- 中断恢复要求重试时 `--dest` 和原来一致，否则报 `publish_conflict`。
- 审计 M-3：非轮询的 RPC（pdf_info、pdf_text、ocr_image、ocr_submit）超时上限沿用 `max(30, job_timeout)`，默认 7200 秒；超时报 `job_timeout tool=<工具>`。initialize 超时报 `job_timeout` 但不带工具名。同步的 `ocr_pdf`、`ocr_image` 可能确实要跑很久，缩短时限需要规划方给数。
- 审计 M-4：服务的 setsid 子孙进程如果继承了 stdout，add 会一直挂住。只读看过真实服务的源码，它不 setsid。
- 审计 M-8：add 会把已有候选根的权限 fchmod 成 0700，spec 只规定了新建时用 0700。
- 审计 M-9：只要有一个 candidate.json 坏了，整个 list 就以 `invalid_candidate` 失败。
- 审计 M-11：slug 按码点截到 80 个字符，没有字节上限。80 个 4 字节字符会得到 323 字节的文件名，在 255 字节上限的文件系统上会失败（没在 Linux 上实测）。
- 审计 M-12：一是替换前重读签名和 `os.replace` 之间还有微秒级的竞争窗口；二是 `os.link` 报 ENOTSUP 或 ENOSYS 时，会退回到会覆盖的 `os.replace`。
- 审计 M-13：OCR 正文先写在 `$TMPDIR/memfw-ocr-work-*`（0700）。正常结束会删，被 SIGKILL 时会残留。
- 审计 M-14：验收套件夹具里的 `os.killpg` 在 macOS 上对僵尸进程会返回 EPERM，高负载下偶发失败。这要由验收作者改套件，并重算 MANIFEST。
- r2 审计 M-e：中断后可能卡住、需要人手工处理的情形：(1) 一次 approve 在备份之后被杀，另一个候选随后发布到同一路径并成功，前一个的 approve 永远报 `publish_conflict`、reject 永远报 `publish_in_progress`；(2) 中断后人改了那份笔记，同样两边都卡住；(3) r2 之前格式的标记遇到替换。privacy 都是安全的（失败即关闭）。手工解开的步骤见 README「发布中断后卡住时的人工处理」。没有提供自动的「放弃发布」命令。
- r2 审计 M-g：读备份时没有大小上限，异常大的备份文件会被整个读进内存后才报 `publish_conflict`。
- r2 审计 M-h：`memfw-mcp-stdio` 的 `parsing.py` 把超过 64 位数字的 JSON 整数统一解码为 null，这是库级的行为变化；`_try_parse_json_container` 那条路径没有这个上限，两条路径口径不一致。目前唯一的使用方是本适配器，它读到的字段超限时会失败即关闭。这个变化只记在本文件里，`memfw-mcp-stdio` 自己的文档没写。
- r2 审计 M-i：spec 新增的 16 个场景（`publish_in_progress`、恢复流程、信任边界）验收套件 c6c2e23b 还没覆盖，等验收方补；r3 改动的提交判定、新建发布的顺序也需要规格维护方同步（见 r3 开发报告）。
- r3 复审 N-d：标记里写超大整数（例如 5000 位的 `ledger_count_before`）时，解析报 `internal_error` 而不是 `publish_conflict`；不写任何东西。
- r3 复审 N-e 与信任边界：legacy（r2 之前格式）标记，或把 `ledger_count_before` 写成 0，会回到 r2「扫整个账本」的提交判定；只能靠伪造候选根做到，与 M-a、M-b 同属信任边界。r3 复审维持 M-a 的定性：如果有 agent 能写候选根并伪造一份 public 的旧 sidecar 备份，catalog 可能长期把 local-private 笔记列成 public，`list` 也不会告警。缓解办法是候选根只给受信 agent 写权限；0.8.3 评估是否给备份加核对。
- 验收覆盖缺口（minimax OCR 验收 Q2）：恢复分支、停下即不写、候选根不可信、路径安全、权限，以及公开钩子 `rollback_after_interim` 的一批规格场景还没有黑盒覆盖，由补卡 `minimax-ocr-accept-r3b` 补齐；kill 矩阵由审计覆盖。
- 整合审计 int082b-2a F2：伪造标记（连同伪造的 approved 账本记录）把路径和哈希指向一份已发布的笔记时，「已提交」分支核对磁盘通过，approve 报 `approved` 并收尾；输出里的 `privacy` 取自标记（例如 `public`），而磁盘上那份笔记的 sidecar 不变（例如仍是 `local-private`），catalog 按 sidecar 列出。也就是说，这时输出的 privacy 不代表实际生效的 privacy。只能靠伪造候选根做到，与 M-a、M-b 同属信任边界。
- 整合审计 int082b-2a F3：合法发布已经提交（账本里有这次的 approved），但在收尾前中断；之后人改了那份笔记。重试 approve 会核对磁盘不符而一直报 `publish_conflict`，reject 一直报 `publish_in_progress`，list 一直告警 `publish_incomplete`。privacy 是安全的（失败即关闭）。按 README「发布中断后卡住时的人工处理」解开：第 4 步选「留磁盘上现在的内容」，第 5 步移走标记和备份，第 7 步再决定该候选 `approve` 还是 `reject`。
- r2 审计 M-k：r2 开发报告「22/27 条 base 红」里有 7 条的红只是因为钩子在 base 上不存在，不是行为缺陷。r3 的 M-c、M-j 用例里也有这种情况（`rollback_after_meta_removed` 是 r3 新增的钩子），r3 开发报告已分开计数。

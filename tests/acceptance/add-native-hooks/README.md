# add-native-hooks 验收套件（黑盒，独立测试者 glm-2）

依据：`openspec` 草稿 `changes/add-native-hooks/` 的 `proposal.md` 与 `specs/agent-hooks/spec.md`
（2026-12-03 版：13 需求 / 46 场景，spec sha256 `56af3f94ccf1fd1851d1ba38c6c3f308bb0377a6f7e029fde9899756ea24eb12`），
tasks.md 的 T1–T7，上一级 `CONVENTIONS.md` §6.1（参数边界）和 §6.2（测试钩子）。
只通过公开入口观察：`memfw` CLI（`memfw hook …`）、`memfw-mcp` stdio 服务、hook 状态目录和命令写出的文件。
不读 `src/`、`packages/`，不读 design.md、开发报告和开发工作树。合成数据全部编造：临时目录里的 vault、
编造的记忆和会话 id、隔离的 `HOME` / `XDG_STATE_HOME`、伪造的 agent 设置文件；不装任何真实钩子。

## 怎么跑

```sh
# venv 必须按锁文件装（memfw --help 的排版依赖 typer 版本）：
#   uv sync --frozen --extra dev && uv pip install -e packages/memfw-catalog-contract -e packages/memfw-catalog
#   （3.11：UV_PROJECT_ENVIRONMENT=.venv311 uv sync --frozen --extra dev --python .venv311/bin/python，再补上面两个包）
#   能力表和 print-config 的测试还要装适配器包（按它的 README 构建 wheel，它不是 workspace 成员）：
#   uv build --wheel ./packages/adapters/memfw-adapter-agent-native -o <dir> && uv pip install --no-index <dir>/*.whl
.venv/bin/python -m pytest tests/acceptance/add-native-hooks -q -p no:cacheprovider
.venv311/bin/python -m pytest tests/acceptance/add-native-hooks -q -p no:cacheprovider
.venv/bin/ruff check --no-cache tests/acceptance/add-native-hooks
```

跑之前清代理（`HTTP(S)_PROXY`、`ALL_PROXY`、`NO_PROXY`，大小写都清）。套件自己给每个 `memfw` / `memfw-mcp`
子进程一个干净环境：只继承 `PATH` / `TMPDIR` / `LANG` / `LC_*` 等少数变量，`HOME` 和 `XDG_STATE_HOME` 指到
测试的临时目录，工作目录是测试自己的空目录（不是检出目录），`clean_env` 拒绝用 `extra_env` 覆盖 `HOME`；
真实的 `~/.local/share/memfw`、`~/.local/state` 既不读也不写。不经 `clean_env` 的只有几个不跑 memfw 的辅助
子进程：字节码预热的 `compileall` 用 `clean_env(home)`，`ps` 只带 `PATH`，解析命令串的 `/bin/sh` 只带 `PATH`
且在新建的临时目录里运行。上级 `tests/conftest.py` 的 `guard_real_home` 守卫在运行器进程里另外拦对
`~/.local/share/memfw`、`~/.local/share/fleet-memory`、`~/Library/LaunchAgents` 的访问；它不覆盖
`~/.local/state/memfw` 和 agent 设置文件，那几处靠本套件自己的隔离和收尾时的元数据核对（rev9 报告 §5）。
全套 438 项；交付 `a755873e` 上两个 Python 各约 5–6 分钟（机器负载 11–16 时；超时场景要等真超时）。

## 目录

| 文件 | 作用 | 项数 |
|---|---|---|
| `test_t0_golden_closed_state.py` | T2：关闭态金样的回放（录在开发所基于的 `f30ab40c` 上；`tools/list`、`resources/list`、`memory_context` v1 默认 / v2 `phase: start` / v2 `phase: closing`，前后 vault / HOME / XDG 指纹不变，HOME 下没有默认状态目录）、「帮助文本只多一行」、金样文件自检 | 3 |
| `test_t1_session_start.py` | `session-start 输出可注入的开场上下文`（4）、`依赖 memory_context 的 phase，缺了就降级`（1）、`隐私与字节上限`（4）；同一场景「超上限按条截断」再加两种「30 短 + 1 长」数据（混排、含控制字符）× 4 个上限的两条测试：保留的条目都完整、放得下的不删 | 39 |
| `test_t1_closing.py` | `closing 输出回写建议清单`（2）、`会话标识`（3），加「stdin 管道一直开着不关也不写」、需求正文的「正文转义规则同 session-start」和同一场景「超上限按条截断」的 closing 半边（都经替身改写 hint 构造） | 22 |
| `test_t1_ingest.py` | `ingest-conversation 只排队、不阻塞`（4） | 9 |
| `test_t1_capabilities.py` | `能力表声明格式`（4），加 `unknown_agent` 和「额外声明入口能加载一份合法声明」的对照，再加 9 项只依据适配器包 README 的测试（同一 agent 声明两次、替换随包声明、符号链接的目录 / 文件、标识和文件名不一致、64 KiB 上限、`--json` 是数组、默认输出每份一个 YAML 文档、fixture 不用于 `print-config`） | 15 |
| `test_t1_timeout_degrade.py` | `硬超时`（4）、`一律静默降级`（4） | 44 |
| `test_t1_degraded_log.py` | `degraded 记录`（5），加状态目录解析顺序 | 29 |
| `test_t1_readonly_isolation.py` | `只读、不带凭证、不改设置`（4），加命令前后进程表（没有遗留子进程） | 23 |
| `test_t1_print_config.py` | `print-config 只打印建议的钩子配置`（5）；命令串按 `/bin/sh` 的规则解析 | 26 |
| `test_t3_param_boundaries.py` | T3：`--agent`、`--root`、`--clearance`、`--session-ref`、stdin 的 `session_id` 逐项测「不存在、空串、纯空白、非字符串、null」，加 `--timeout` / `--max-bytes` / `--on-fail` / `--state-dir` / `MEMFW_ROOT` 的边界，再加九个选项 × 三条命令的「选项后面没有值」 | 166 |
| `test_t4_leak_checks.py` | T5：合成秘密串和正文标记在 stdout / stderr / degraded 记录 / 记录旁边的文件 / 队列文件里的泄漏检查，九个原因词各一遍，带会话标识的成功调用之后记录旁边不留会话标识 | 39 |
| `test_t6_device_selfcheck.py` | 装置自检（不依赖交付）：子进程环境、绊线（含「已装载」记录）、指纹、比较口径、shell 解析、合成 vault 的前提、替身（失败路径、记账、退出报告只来自 atexit、外层字典算一条、hint 改写、`multiprocessing` 的 spawn 也会被绊线记下）、字节码冷缓存与预热、帮助文本稳定性、help 规则只认一行 `hook`、help 规则只抹掉 typer `Options` 面板的排版；另有两条回归护栏（`memfw hook` 不带 / 带不认识的子命令时没有堆栈） | 24 |
| `anh_support.py` | 共享帮助：子进程、合成 vault、MCP 客户端、绊线、指纹、降级断言、shell 解析、spec 常量。不依赖 pytest，录制脚本也用它 | — |
| `anh_fixtures.py` | pytest fixture（`harness`）和 `delivered` 标记 | — |
| `anh_cases.py` | 合成数据：标题、正文、标记、伪造的 agent 设置 | — |
| `anh_doubles.py` | closing 响应替身。**由被测进程导入**（`PYTHONPATH` + `sitecustomize.py`），只用标准库和 extend-memory-context 规格公开的登记表名；它记下自己经手了几次调用、给几条建议加了键（逐条的 `kind` / `tool`）、改写了几条 hint（套件侧变量 `ANH_CLOSING_DOUBLE_HINT` 打开）、遇到哪些它不认识的返回类型，退出时写进报告并标 `exit_report`；测试进程只读报告 | — |
| `anh_record_golden.py` | 金样录制脚本（`--record` 录、`--check` 复录比对） | — |
| `anh_probe_degraded_record.py` | 探针（pytest 不收集）：重复跑一次 `bad_args` 降级，数有多少次没写 `degraded.jsonl`——交付上偶发丢记录（见「规范缺口」里的 `limit_tokens` 下一条），并行多开几个进程、期望 `missing: 0`，否则退出 1 | — |
| `anh_golden.py` | 金样数据，脚本生成，不要手改（录在开发所基于的 `f30ab40c` 上；rev8 时录在 v0.8.0 之上的套件提交 `1c25a340`，见下面「固定时钟与比较口径」） | — |

没有 `conftest.py`：两个套件都带同名 `conftest.py` 时，pytest 默认的 `prepend` 导入模式没法在一次运行里
同时收集。fixture 放在 `anh_fixtures.py`，测试文件写 `from anh_fixtures import harness as harness`。

## 标记（T7 之后）

* rev8 时新行为全部标 `@delivered("…")`（`pytest.mark.xfail(strict=True, raises=AssertionError,
  reason="add-native-hooks not delivered: …")`）。**rev9 在交付 `a755873e` 上去掉了全部标记（tasks.md T7）**：
  第一遍原样跑出 358 个 XPASS(strict)（去标记的信号），第二遍去标记后这些全部通过。现在没有任何测试带
  xfail；交付不满足的测试就是普通的红，rev9 报告逐条归类（实现缺陷 / 测试缺陷 / spec 不清楚）。
  `anh_fixtures.delivered()` 留着，换一个基线提交重新钉基线时用。
* `raises=AssertionError` 的意思不变：测试自己的 bug（`KeyError`、`json.JSONDecodeError`）是普通的 FAILED，
  不会冒充「预期内的红」。装置自己的失败（`memfw init` / `memfw add` 建库失败、MCP 服务起不来、MCP 准备
  调用报错）抛 `anh_support.SetupError`（`RuntimeError` 的子类），同样不被吞掉。所以每条测试都先断言产品
  行为（退出码、stderr、stdout），再解析输出、读文件。
* 从不标 xfail 的回归护栏：关闭态金样的回放、装置自检、金样文件自检，以及「`memfw hook` 不带子命令 /
  带不认识的子命令时没有堆栈」的护栏（它们只断言没有 `Traceback`，基线上就成立，放在
  `test_t6_device_selfcheck.py`，不带场景链接）。
* 基线（v0.8.0）上所有新行为测试的红都是同一类：`runtime command must exit 0 … returncode: 2 … No such
  command 'hook'`（typer 对不存在的子命令的用法错误）。


## 固定时钟与比较口径（T2）

* CLI 有公开的固定时钟：`memfw --now <ISO> --id-seed <seed>`。合成 vault 就是这样建的（`anh_cases` 里每条
  记忆有自己的 `--now`），所以 vault 字节每次相同。
* `memfw-mcp` 没有固定时钟入口（`docs/architecture.md` 写明 `--now` 是 CLI-only）。套件试过用
  `sitecustomize.py` 在服务进程里冻结 `datetime`，产品立刻报 `now must include a timezone`（它对时钟值
  有自己的校验），所以不走这条路。MCP 金样的比较口径是：原始 JSON-RPC 行里只把两个每次调用都变的值换成
  占位符——请求 id（`<ID>`）和 `generated_at` 时间戳（`<TS>`），其余字节逐字节相等
  （`anh_support.normalize_rpc_line`；金样自检会确认录下的行里没有残留的原始时间戳）。
* `memfw --help` 的金样是 80 列的原文（子进程固定 `COLUMNS=80`、`TERM=dumb`）。「帮助文本只多一行」用
  `difflib` 比较基线金样和当前输出：恰好一个 `insert`，插入的一行是 `│ hook` 命令行，其余全等。这条规则
  只写在一处（`anh_support.help_text_changes` / `help_difference_is_allowed`），回放测试和
  `anh_record_golden.py --check` 共用：`--check` 在交付上应当报
  `identical except the allowed `hook` row in help`，在录制提交本身报 `identical`，别的都是 `DIFFERENT`。
  help 的排版跟 typer 版本走：CI 不按锁文件装（`pip install -e '.[dev]'` 解析到 typer 0.29，锁文件是
  0.27.3），0.29 给布尔 flag 加了 `<bool>` 元变量、`Options` 面板的描述因此换行不同。所以比较前两份文本都先过
  `anh_support.canonical_help`：只在 typer 自己的 `Options` 全局选项面板里，把每个选项（含换行出来的续行）
  合成一行「单词用单个空格连接」，并去掉紧跟选项名的 `<bool>`；选项名、其他元变量、描述里的每个词都保留，
  所以选项增删、改名、改元变量、改描述仍然是差异。面板以外（usage、命令面板，`hook` 行就插在这里）仍逐字节
  比较，`hook` 行仍必须是恰好一个物理行。装置自检 `test_help_rule_ignores_only_the_typer_layout_of_the_options_panel`
  钉住这条口径。命令面板将来若被新 typer 重新排版，这条测试照样会红（那时要重新看，不是放宽）。
* **金样录在开发者实际基于的提交上**（tasks.md T2）：现在是 `f30ab40c`（`codex/add-native-hooks` 的基，
  `9f8ecc93` 之后 17 个提交，含 `extend-memory-context`）。rev8 录在 v0.8.0 之上的 `1c25a340`，那时没有
  这个提交可用。两个录制之间同一配方录出的样本差在三处，全部来自 `extend-memory-context` 改了公开面，
  和 hook 无关：`tools/list` 里 `memory_context` 的 `inputSchema` 多出 `slot_budgets`、`phase`、`query`、
  `session_ref` 四个属性；v2 `phase: "start"` 的应答多一个顶层键 `phase`；v2 `phase: "closing"` 的应答在
  v0.8.0 上是忽略 `phase` 后的普通上下文包，现在是 `{v, phase, generated_at, writeback}`。
  `help`、`resources_list`、v1 默认调用三份在两个录制提交上相同。所以旧金样在交付上会让
  `test_closed_state_golden` 假红（3 个 RPC 样本），换金样不是放宽，是把基线对到 T2 说的那个提交。

## 装置

* **干净环境**：子进程只继承 `anh_support.KEEP_ENV` 和 `LC_*`；代理、`MEMFW_*` / `ANH_*` / `FLEET_*` /
  `PYTHON*` / `XDG_*`、运行器的 agent token 和桌面设置都不进产品进程（装置自检先往运行器环境里塞一个代理、
  一个 token 样的变量再验证它们到不了子进程）。测试要的开关经 `h.env(...)` 显式给（`None` 表示删除）。
  经 harness 起的产品子进程（`h.run` / `h.hook` / `h.server`、建库）还拿到测试自己的 `TMPDIR`（`h.tmp`；模板建库、模块级共享库的建库和录制脚本也各用自己的临时目录；rev9 对抗审查：原来继承运行器的，产品的临时文件会落在谁也不看的地方）。`test_no_network` 断言运行时命令前后 `h.tmp` 的指纹不变——指纹含目录自己的 mtime，所以「建了又删」的临时文件也会显示成 `.` 被修改（Python 自己的 `tempfile` 探测就会这样；交付不碰 `tempfile`），spec 不允许 `<state-dir>` 以外的任何写入（spec：写文件的范围只有 `<state-dir>` 下那几样）。
* **绊线**（`h.tripwire()`）：往 `PYTHONPATH` 前面放一个 `sitecustomize.py`，在产品进程里把
  `socket.socket.connect` / `connect_ex` / `sendto` / `sendmsg`、`socket.create_connection`、名字解析
  （`getaddrinfo` / `gethostbyname*` / `getnameinfo`）和所有起子进程的入口（`os.fork` / `posix_spawn` /
  `exec*` / `system`、`subprocess` 的 `_fork_exec`）换成「记一行 JSON 再抛 `OSError`」；同一个替身还放进
  `sys.modules["_posixsubprocess"]`，所以 `multiprocessing` 的 spawn 方式（它按名字直接 import 这个 C 模块）
  也会被记下（装置自检；rev9 对抗审查指出原来这是个盲区）。装载时先记一行
  `armed`：`assert_no_network` / `assert_no_spawn` 先要求这一行存在，所以「sitecustomize 没被导入」和
  「产品没碰网络」分得开。只在子进程环境里设了 `ANH_TRIPWIRE_LOG` 时生效；日志文件由测试读。
  直接用 `_socket.socket`（C 模块）的代码拦不住（替换那个名字会让 `socket.py` 自己无限递归）。
* **closing 替身**（`h.closing_double()`）：场景「不认识的键被忽略」需要 closing 响应里某条建议多一个键
  `node_id`。替身按 extend-memory-context 规格公开的登记表 `memfw.context.writeback.WRITEBACK_GENERATORS`
  把 `free` 生成器包一层（每个属性和 `__call__` 都转给真对象，返回的建议各加 `node_id: "n-1"`），仍登记在
  `free` 名下（一层覆盖视图，别的名字仍到原登记表里查），并把已绑定原登记表的模块重新绑定到视图上。
  它经手了什么写进 JSON 报告：调用过哪些方法、给几条建议加了键（`tagged_count`，rev9 起还有逐条的
  `tagged_suggestions`：每条的 `kind` / `tool`）、遇到哪些它不认识的返回类型、委托时的错误；进程退出时经
  `atexit` 重写一次并标 `exit_report: true`（安装时那一份也带计数，全为 0）。测试用 `assert_double_exercised`
  要求「至少加了一条、没有不认识的类型」，再要求报告是退出时那一份（否则计数为 0 只说明产品不是正常退出）、
  加了键的那几条就是渲染出来的那几条；另外把同一个替身装进 MCP 服务进程，走公开入口
  `memory_context(v=2, phase="closing")` 确认 `node_id` 真的到了响应层，所以产品没走登记表、生成器返回的是
  替身加不了键的对象、或外层把键剥掉了，测试都会红而不是空转。交付 `a755873e` 上的实测报告：`installed: true`、
  `calls: ["applicable", "generate"]`（生成器不是经 `__call__` 调的）、`tagged_count: 3`、`unexpected_types: []`。
  基准运行用同一个 `sitecustomize.py`、只是不打开开关。基线上没有这个登记表，报告写 `installed: false`。
* **指纹**（`anh_support.fingerprint`）：路径 → 类型、大小、mtime_ns、权限位、sha256；根本身是 `"."` 一项
  （根目录的 mtime 会因为「建一个锁文件再删掉」而变），目录和符号链接也列（新建目录就是写、符号链接不跟进）；
  读不了的文件（0000 的合成设置）没有 sha256，但大小、mtime、权限位照样比；列不出内容的目录标
  `unreadable: true`，不会被当成空目录。
  mtime 的分辨率跟文件系统时钟走：Linux 用粗粒度（jiffy 级，1–10 ms）时钟打时间戳，同一个 tick 里先后两次改动
  的 mtime_ns 相同。真实测试里两次快照之间要起一个产品进程（远长于一个 tick），所以不受影响；装置自检里
  「建锁再删、根目录 mtime 要动」紧挨着快照，先用 `os.utime` 把根目录 mtime 拨回一小时，再快照、建锁删锁。
  不拨回时的失败率出自**两次互相独立的实验**，两个数字各算各的，不要合并。两次都在 0.8.2 发版前的 Linux CI
  模拟容器里（ubuntu 24.04、aarch64、Python 3.11.18，数据放在 tmpfs 上），跑的都是还没拨回的这条自检
  （`314b9cc6` 上的版本；到修复提交 `8481cef4` 之前，这个文件和 `anh_support.py` 都没改过）：
  ① 复审 r2 I-5 的验收作者（报告 `claude-T-accept-082-i5` §3.3 B1，报告写明 Linux 内核 6.8）：CI 模拟的全量
  运行里这条红了，之后单独重跑 5 次，红 4 次；② CI 模拟修复的开发方（报告 `claude-082-ci-sim-fix` §3 表第 4 条，
  裁定 C-2）：在同一配方的开发容器里跑 12 次，红 6 次；加上拨回之后在容器里跑 15 次，15 次全过。
  两份报告都只写了次数，逐次运行的日志没有存档；I-5 全量运行里那一次失败（`root mtime did not move`）留在
  它的 CI 模拟日志里。0.8.3 之前测试注释里的「4 runs in 5」和这里原来的「12 次红 6 次」分别是这两次实验，
  不是同一组数据的两种写法（0.8.2 发版复审 r3 m-1）。
* **字节码预热**：Python ≥ 3.12 第一次编译带非法转义的第三方模块（jieba）时会往 stderr 打
  `SyntaxWarning`，而套件断言「stderr 恰好一行」。`anh_support.init_template`（每次会话建模板时调用一次，
  录制脚本也走它）先对 venv 的 site-packages 跑一次 `compileall -q`；产品代码（`src/`）不在其中。
  装置自检用一个私有的 `PYTHONPYCACHEPREFIX` 演示「冷缓存会警告、`compileall` 之后不警告」，并确认
  会话预热之后 `memfw --version` 的 stderr 是空的。
* **shell 解析**（`anh_support.shell_words` / `shell_value`）：`print-config` 打印的命令串交给 `/bin/sh`
  去拆（`set --`，不执行命令本身；但 `$(...)` 和反引号是会被求值的，所以这个 shell 拿到的是空 `PATH`
  和一个新建的临时目录），所以双引号里没转义的 `$` 会被当成变量展开——`shlex.split` 看不出这一点。
* **setup 失败**（`anh_support.SetupError`）：建库、起 MCP 服务、MCP 准备调用失败时抛它，不抛 `AssertionError`。

## 规范缺口与推断（都写进了报告的 QUESTION；测试注释里搜 `规范缺口`）

* 「合成 vault 的开场输出」说 `<vault>` 里有 2 条 `shared` 合成记忆就会出现在 `## core`。v0.8.0 上
  `memory_context` v2 `policy: strict` 的 `core` 槽只返回 **anchor 层**的记忆（装置自检
  `test_synthetic_anchors_are_returned_by_the_core_slot` 盯着这个前提），所以合成记忆都用 `--layer anchor`。
  该场景只断言 `## core` 之下的条目（spec 没说默认槽只有 core）。
* 降级提示行「恰好一行」按带结尾换行断言（`stdout == notice + "\n"`）；上下文输出按「`\n` 分行、末尾换行
  不另算一行」读；`pack=<pack_version>` 没给格式，只断言非空；closing 的每个字段占一行（hint 必须单行）。
* 测试钩子 `MEMFW_TEST_HOOK_DELAY_MS` 写的是「组装开始前先停」：只对 session-start / closing 用，不套到
  ingest-conversation 上（它没有组装阶段）。「记一行只含元数据」的 ingest 组改用预填 200 个请求的满队列。
* stdin「最多等 0.2 秒」：测试用 `stdin_open=True` 让管道一直开着，断言命令照常成功、输出等于没有会话
  标识的输出、墙钟不超过硬超时的 3.0 秒；0.2 秒本身从外部量不出来（进程启动在本机就要 0.7–1.5 秒）。
* 能力表的「额外声明目录」测试入口：spec 只说「由 design 定、写进 README」，测试者不读 design。rev9 按
  适配器包 README 改成了真实入口 `memfw hook capabilities --extra-declarations-dir <directory>`（只认目录下
  直接的常规文件 `<agent>.yaml` / `<agent>.yml` 且文件里的 agent 标识要一致，不能是符号链接，单文件 64 KiB，
  同一 agent 声明两次是错误，fixture 不用于生成配置）；`test_t1_capabilities.py` 顶部一处常量 + 一个小函数
  （`load_extra_declarations`）。rev8 用的占位环境变量产品不认，三个拒绝场景因此假红。README 没给原因词的
  错误（`duplicate_agent` / `invalid_declaration` / `invalid_declarations_dir` 是实测看到的，没写进断言）只断言
  「退出码 1 或 2、stderr 恰好一行 `error: <原因词>`」。`capabilities` 成功时 stderr 是否为空、`--agent`
  过滤时校验的范围 spec 没写：按「为空 / 不断言」写。
* closing 响应多一个 `writeback.extra` 键这一半，替身从登记表注入不进去（外层结构由 closing 统一生成）；
  测试改为断言真实响应里本来就有的其他键（`schema` / `advisory` / `cited_ids` / `cited_basis`）没有被
  渲染成字段行。
* `print-config` 的「合法 JSON、顶层只有 `hooks`」只对 claude-code 断言（spec 只写了这一家的格式）；
  codex / gemini-cli 只断言对每家都成立的文本层内容。模板里的超时字段只认名字里带单位的键
  （`timeout` / `timeout_s` / `timeout_ms` …），别的名字不猜。
* 各处「推荐答案」的参数边界（`--agent` 空串 / 纯空白 / `operator` / 201 字符、`vault_unreadable` 的触发条件
  （`vault.yaml` 在但打不开 / 是目录）、`--on-fail` 非法值、不带 scheme 的主机名、ingest 对 URL 形式的
  `--root` 等）在测试注释里标 `规范缺口`，逐条见报告。交付 `a755873e` 上和测试的读法不一致、仍然红的
  参数边界（都等 spec 裁决，断言没改）：`--root ""` / 纯空白和 `--state-dir ""`——交付 `bad_args`，测试按
  「等于没给」读 `no_vault`；`--timeout " 2 "`——交付接受，测试按 `bad_args` 读（`--max-bytes " 2048 "`
  交付是 `bad_args`，两个选项不对称）。选项后面没有值（`--timeout`、`--root`、`--agent` … 九个选项 ×
  三条命令）交付都是 `bad_args`，`test_option_without_value_is_bad_args` 27 项全过——rev9 更正：`--timeout`
  缺值曾被归成「spec 不清楚、交付忽略它」，对抗审查指出那一组测试在缺值时根本没把 `--timeout` 传进去，
  是测试缺陷，不是交付的问题。
* hook 把 `--max-bytes` 的数值当 `limit_tokens` 传给 `memory_context`（spec 第 37 行只列了 `v` / `phase` /
  `policy: "strict"`，明说不传 `slots`，没写 `limit_tokens`）。96 组黑盒扫描里被 token 截断的条目一次都没
  活到输出（hook 不渲染响应里 `truncated_ids` 列出的条目），但小上限 + 正文含控制字符时会多删放得下的
  条目（40 条短记忆渲染只要 805 字节，`--max-bytes 1024` 只给 24 条、报 `items=17`）。
  `test_over_limit_keeps_every_entry_that_fits` 在两个控制字符节点上是红的（「直到…都放得下」读作不多删，
  和另一条截断测试同一个读法）；大上限下比标准调用多给（`@65536` 给 8 条，标准调用只有 1 条）只是 spec
  没写，没有测试。
* 能力表：README 只说「is an error」的几类（重复、符号链接、标识不一致、超 64 KiB）退出码是 1 还是 2、
  原因词是什么，spec 和 README 都没给；`capabilities --agent <别家>` 时目录里另一家的坏声明不报错，spec
  第 320 行「有不合格的声明」的范围没写。
* ingest-conversation 不看 `--root` 指向的路径存不存在（它 SHALL NOT 读 vault；场景「写一个请求」不给
  `--root` 就要求成功）。通用约定「`--root` 和 `MEMFW_ROOT` 都没有按 `no_vault` 降级」对 ingest 怎么适用，
  spec 自身不一致，见报告 QUESTION。
* `degraded.jsonl` 的锁文件：spec 允许写「它的锁文件」，没写名字、成功的调用能不能创建、是否保留；
  测试不认名字，只认样子：直接位于状态目录下、不是 `degraded.jsonl`、不超过 64 字节、`0600`、里面没有
  路径分隔符 / 花括号 / 换行 / 控制字符 / 记录行的普通文件才当作锁文件放行（rev9 对抗审查：原来「任何
  不含记录行的普通文件」都放行，一个装着整条命令行的假锁文件 45 条测试都没红）；状态目录下记录以外的
  文件也进 T5 的泄漏扫描。
* closing 的 `text:` 行的转义没有测试（`free` 不带 `text`，替身只改写 `hint`）；多行 hint 怎么渲染 spec
  没写，不测。closing 的 `--max-bytes` 截断（「条目或建议」）rev9 用替身的长 hint 补了
  `test_over_limit_truncates_whole_suggestions`。
* **偶发的实现缺陷（交付 `a755873e`）**：降级记录会被静默丢掉。套件的 T5 测试在一次定向运行里抓到一次
  （`bad_args` 降级打印了那一行 stderr、退出 0，`hooks/` 里只有 `degraded.lock` 和一个
  `.degraded.lock.<hex>.tmp`，没有 `degraded.jsonl`）；探针 `anh_probe_degraded_record.py`：12 个进程并行、
  机器负载 15–24 时 24,300 次里丢了 27 次（5 个批次里 2 个批次出现：3600 次丢 19、3600 次丢 8），都是「同一瞬间
  所有在跑的进程一起丢」（每次耗时都正常，状态目录连建都没建）；串行 400 次和其余变体都是 0。spec 只允许三种不写记录的情形（状态目录在 vault 里、是
  符号链接、不可写），不包括「写得太慢」。写不成测试（它按产品出错的概率抖），所以留探针；现有的
  「记录必须真写出来」前提断言（`_record_bytes`）就是偶然的探测器。
* 对抗审查指出、黑盒能构造但 spec 没明文、没有写成测试的（都进报告 QUESTION）：声明里 `agent` 的值不按
  app 名规则校验（`agent: synthetic agent` 的声明被静默跳过、不报错；`agent: operator` 被接受）；
  `--extra-declarations-dir` 指向不存在的路径 / 普通文件 / 符号链接时退出 1（`invalid_declarations_dir`，
  没有 `agent=`），按通用约定更像用法错误 2；`config_format` / `skills.format` 填不存在的模板名 / 格式名
  被接受；session-start / closing 没有断言「不起子进程」（spec 只对 ingest 明写）；交付对 `--root ""`
  给 `bad_args`、对 `MEMFW_ROOT=""` 却当没给，自身不对称。
* 没有黑盒构造、所以没有测试的 spec 句子：degraded 槽的 `<!-- memfw:degraded-slots … -->` 行（造不出降级的
  槽）；「追加时持文件锁」（小写入在 POSIX 上本身就原子，并发测试证不了伪）；`print-config` 的 `no_hooks`
  （三家样例都是 L3，fixture 声明又不能用于 `print-config`，造不出一个非 L3 的 agent）；「vault 配置为
  远程后端」（spec 和公开文档没给配置键，只有 `--root` 是 URL 这一种）。

## T7（交付后）——rev9 在交付 `a755873e` 上做过的

1. 金样重录在开发所基于的 `f30ab40c`（`anh_record_golden.py --record`，临时工作树 + 按锁文件装的 venv）；
   在交付上两个 Python 的 `--check` 都是 `identical except the allowed `hook` row in help`，
   `test_closed_state_golden` 通过。两个录制提交之间差在三处 MCP 样本，全部来自 `extend-memory-context`。
2. 去掉全部 `@delivered`：第一遍原样 385 项 = 20 passed + 358 XPASS(strict) + 7 xfailed，第二遍去标记后
   358 个 XPASS 全部通过。7 个 xfailed 里的 6 个仍是红（`--root ""` / 纯空白、`--state-dir ""`、
   `--timeout " 2 "`：spec 没写的读法分歧）；第 7 个（`--timeout` 缺值）经对抗审查确认是测试缺陷
   （测试没把选项传进去），已修。另有 2 个红来自 `limit_tokens`（见上）。最终 435 项 = 427 passed +
   8 failed，py3.14、py3.11 和沙箱 + 假 `HOME` 三遍逐项一致（rev9 报告 §2）。
3. 能力表入口按适配器包 README 改成 `--extra-declarations-dir`；closing 替身在交付上装上了、真的经手了三条
   建议（`calls: [applicable, generate]`、`tagged_count: 3`），并补了「响应层确实带着 `node_id`」的前提。
4. 测试缺陷在交付上逐个修掉（断言没有放宽，每处都是「原断言 → 新断言 → 依据」）：`HOME_STATE_REL` 漏了
   `.local` 的点（两处，一条断言因此恒真）；`--memfw-bin` 加引号后的原始前缀断言；ingest 对不存在 root 的
   过度推断；成功的 ingest 留下锁文件被当成「写了记录」；泄漏测试的 state-dir 撞名落进 vault；占位的环境
   变量入口。
5. 时间类断言按 spec 原数（墙钟 = 超时 + 1.0 秒）。`--timeout 0.5` 的上限 1.5 秒是最紧的一条：负载 12–17 时
   实测最大 0.83 秒；更高负载下可能抖，抖了先看机器负载再判，不改断言。
6. 只读审计 + 加固（子进程环境和私有 `TMPDIR`、工作目录、合成设置加 `.codex/hooks.json`、`/tmp`
   字面路径的前后断言）；对抗审查（全新上下文，同厂商）第一轮不通过，修复提交 `a9c1cc25`。收尾用
   `sandbox-exec`（拒写真实的 agent 目录和 `~/.local/{state,share}/memfw`，拒读四份设置文件）加
   `env -i` 假 `HOME` / `XDG_STATE_HOME` / `TMPDIR` 跑了一遍全量：和正常跑逐项一致（沙箱里 setuid 的
   `ps` 不能 exec，用一个 `libproc` 写的 `ps` 替身放在 `PATH` 前面，遗留进程检查照常）。
   真实设置文件的 size / mtime / birth / inode 和 `~/.local/state/memfw` 的不存在，开工时、每次全量
   跑前、跑后三次快照一致（rev9 报告 §5）。

留给规划者裁决的：上面「规范缺口」里仍然红的几条，以及报告的 QUESTION（`limit_tokens`、空值选项的原因词、
README 错误类的退出码和原因词、`--agent` 过滤的校验范围、锁文件的命名）。

## r2（2026-12-07）——按规划方裁定 Q17–Q32 改套件，被测 grok-7 r2 `f8950cf4`

依据：`inbox/reports/planner-rulings-hooks-q17-32-20261206.md`（已审定）。spec 草稿本身没改，裁定是权威口径。
每处改动在提交信息里写了 Q 号（`git log cb0440ce..glm2/t6-native-hooks-r2`）。

| Q | 改动 | 文件 |
|---|---|---|
| Q18 | `--root ""` / 纯空白 → `bad_args`（原期望 `no_vault`）；`MEMFW_ROOT=""` → `no_vault` 已有 | `test_t3_param_boundaries.py` |
| Q19 | `--state-dir ""` / 纯空白 → `bad_args`，哪里都不写记录；`MEMFW_HOOK_STATE_DIR=""` 回退到 XDG（纯空白的环境变量裁定没写，不测） | 同上 |
| Q20 | `--timeout` 加 `.5`、`1e0`、`+2`、`2.`、`0_5`、全角；`--max-bytes` 加 `+2048`、`2_048` | 同上 |
| Q17/Q32 | 截断的期望来源改为同参数 MCP `memory_context(v=2, phase="start", policy="strict")`（`MEMFW_MCP_CLEARANCE=public,shared`）的响应条目，逐行断言「最长前缀」；数据加 `plain-ascii`，上限加 65536（大上限必须与标准调用一致） | `test_t1_session_start.py` |
| Q22 | 锁文件按名字 `degraded.lock` 精确断言（原来按「样子」放行）；`<state-dir>` 只许 `degraded.jsonl` / `degraded.lock` / `ingest-queue/`；session-start / closing 成功不创建任何文件；任何命令退出后没有 `*.tmp`（含点号开头） | `test_t1_degraded_log.py` |
| Q21 | ingest 的 `--root` / `MEMFW_ROOT` 指向不存在的路径不算失败 | `test_t1_ingest.py` |
| Q23 | 声明错误精确退出 1（`duplicate_agent` 等）；坏的 `--extra-declarations-dir`（不存在、是文件、不可读、符号链接）退出 2，`error: invalid_declarations_dir` | `test_t1_capabilities.py` |
| Q24 | 声明里 `agent` 值带空格 / 大写 / `operator` / `any` → 退出 1，恰好 `error: invalid_declaration`（不带 `agent=`） | 同上 |
| Q25 | `--agent claude-code` 时别的声明不合格也退出 1，`error:` 行照样输出 | 同上 |
| Q26 | `config_format` / `skills.format` 写不存在的名字 → `invalid_declaration agent=<name>` | 同上 |
| Q27 | `test_no_network` 的每条路径（成功与降级，三条运行时命令）都断言没有起子进程 | `test_t1_readonly_isolation.py` |
| Q30 | 多行 `hint` / `text`：第一行跟在字段名后，续行四个空格，转义同 session-start；空白 `text` 不出行。替身加 `ANH_CLOSING_DOUBLE_TEXT` | `test_t1_closing.py`、`anh_doubles.py` |
| Q31 | 探针加 `--parallel`、数 `*.tmp`（`os.walk`，含点号文件）；正式验收项 `test_t7_degraded_record_load.py`（12 × 2000，`ANH_LOAD_PROBE=1` 时才跑，否则 skip） | `anh_probe_degraded_record.py`、`test_t7_degraded_record_load.py` |
| Q29 | 不改（需要 Leo）：本地照常装适配器 wheel 跑 | — |

r2 的数字、红证和失败归类见 `inbox/reports/glm-2-t6-hooks-r2-20261207.md`。

## r3（2026-12-07）——被测 grok-3 r3 `b785d500`，新增慢导入墙钟用例

r2 套件原样保留（`af494e22` 的 476 项不改）。r3 只新增一个文件：

| 依据 | 改动 | 文件 |
|---|---|---|
| spec「硬超时」：墙钟 ≤ 超时 + 1.0 秒；规划方 r3 卡第 1 条：`--timeout` 内完成的调用不降级 | `sitecustomize` 让 `memfw.hook_context` 第一次查找时先睡 N 秒（测试自己的临时目录，经 `PYTHONPATH`），不碰产品代码。① 导入 1.2 s、无组装延迟、`--timeout 2/5`：必须成功（r2 的固定 ~0.86 s 导入上限在这里红）；② 导入 0.9 / 1.5 / 4.0 s + `MEMFW_TEST_HOOK_DELAY_MS=60000`、`--timeout 2/5`：必须 `degraded timeout` 且墙钟 ≤ 超时 + 1.0 s | `test_t1_slow_import_wall.py`（12 项） |

区分力（2026-12-07，负载 ~10）：grok-7 r2 `f8950cf4` 红 ①×4、绿 ②×8；grok-3 r3 `b785d500` 绿 ①×4、红 ②×8（墙钟 3.14–9.32 s，上限 3.0 / 6.0 s）。
数字和归类见 `inbox/reports/claude-t6-hooks-r3-20261207.md`。

## r4（2026-12-07）——被测 grok-5 r4 `0b314478`，按 spec「第 4 轮澄清」补用例

r3 的 489 项原样保留（`test_t1_slow_import_wall.py` 原 12 项仍是验收门里的确定性判据，不改）。r4 新增 22 项，只经公开入口观察：

| 依据 | 改动 | 文件 |
|---|---|---|
| 第 4 轮澄清「导入拖到总上限附近时按 timeout 降级、在总上限内退出」 + 裁定 Q31「记录预算 ≥ 300 ms，切自墙钟余量」 | ① 原 8 个「慢导入 + 组装永不结束」组合再断言 `degraded.jsonl` 恰好一条 `timeout` 记录（8 项）；② 导入单独 2.8 s、`--timeout 2`：`degraded timeout`、墙钟 ≤ 3.0 s、一条记录（2 项） | `test_t1_slow_import_wall.py` |
| 第 4 轮澄清「`MEMFW_HOOK_STATE_DIR` 纯空白视同没设，SHALL NOT 在当前目录建目录」 | `"   "`、`"\t \n"` × session-start / closing（`no_vault` 记录落到 XDG，cwd 为空，4 项）；× ingest-conversation（队列落到 XDG，cwd 为空，2 项） | `test_t3_param_boundaries.py` |
| 第 4 轮澄清「hint/text 先删控制字符再判空，空则不出行」 | Q30 用例加 `text` = `\x07\x08`、` \x07 `、`​`（3 项）；新增 `hint` 同三档（3 项） | `test_t1_closing.py` |

区分力（2026-12-07，load ~20–30）：r3 `b785d500` 红 N2 ×6、N3 ×6、①×8（墙钟越界）；r4 `0b314478` 绿 N2、N3、②，红 ①×8（`rows=[]`：慢导入下降级不写记录）。
数字和归类见 `inbox/reports/claude-t6-hooks-r4-20261207.md`。

## r5（2026-12-07）——被测 grok r5 `90a78b53`，按 spec「第 5 轮澄清」补用例

r4 的 511 项原样保留（慢导入墙钟 12 项 + 「降级必有记录」8 项是验收门里的确定性判据，不改）。r5 新增 8 项：

| 依据 | 改动 | 文件 |
|---|---|---|
| 第 5 轮澄清「任何按 `timeout` 降级的路径（包括导入慢、组装未开始）都 SHALL 写恰好一条降级记录」；T6 r4 N5 的现场样本（导入 1.1 s、`--timeout 0.2`） | 短超时：导入 1.1 s × `--timeout 0.2`、导入 1.5 s × `--timeout 0.5`，各带 / 不带「组装永不结束」，× session-start / closing。导入比「超时 + 0.4 s」至少长 0.5 s，降级是确定的；断言 `degraded timeout`、墙钟 ≤ 超时 + 1.0 s、`degraded.jsonl` 恰好一条 `timeout`（8 项）。不断言内部常数 | `test_t1_slow_import_wall.py` |

区分力（2026-12-07）：r4 `0b314478` 红 8（`rows=[]`）；r5 `90a78b53` 绿 8。数字见 `inbox/reports/claude-t6-hooks-r5-20261207.md`。

## 修订 S（2026-12-09，0.8.2 发版审计 M-1）

`test_t1_timeout_degrade.py::test_boundary_values_are_valid[0.2]` 加上标记 `load_sensitive`（写法与仓库
`pyproject.toml` 里登记的标记相同，用 `pytest.param(..., marks=pytest.mark.load_sensitive)` 只标这一个
参数）。断言不变。依据如下：发版审计在 py3.14、load1 约 39 时见到一次失败，session-start 用了 0.76 s，按
`timeout` 降级。在 0.8.2 整合 tip `bab5cc86` 上单独跑这一项，py3.14 和 py3.11 各 3 次，6 次全部通过（负载
13–15）。0.2 s 是整条 session-start 的真实预算，在重负载机器上会抖。出现红时，先看机器负载，再单独重跑。

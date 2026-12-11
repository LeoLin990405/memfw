"""T1 -- capability declarations: the ``memfw-agent-capabilities/1`` format.

Requirement ``能力表声明格式`` of ``specs/agent-hooks/spec.md`` -- scenarios
``三份样例通过校验``, ``级别和能力对不上``, ``未核对却没写说明`` and ``未知键``
-- plus two tests that link to no scenario on purpose:

* ``test_unknown_agent_is_a_usage_error`` -- the ``unknown_agent`` exit the
  requirement body states;
* ``test_extra_declaration_entry_point_control`` -- the extra-declarations
  entry point really loads a *valid* declaration.  Without it the three
  rejection scenarios could not tell a wrong entry point from a wrong validator.

The tests at the end of the module check what the spec leaves to design and the
adapter package README states instead (its section ``Capability declarations``):
the shape of the output and the rules of the extra-declarations directory.  They
have no scenario, so their docstrings quote the README sentence they check.

All of it needs ``memfw hook capabilities``, which the v0.8.0 baseline does not
have (typer answers ``No such command 'hook'`` and exits 2); one test also
needs ``memfw hook print-config``.  So every test asserts the exit code before
anything else (under ``@delivered`` in rev8; rev9 removed the markers on the
delivery).

The spec does not fix the output layout of the command: the ``--json`` test of
the scenario ``三份样例通过校验`` searches the document recursively for the
declarations and assumes no top-level structure (the README's "the output is an
array" is checked separately).  Where neither the spec nor the README says
anything about stdout at all, the only thing asserted is that it is not a
traceback.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import anh_support as S
import pytest
import yaml
from anh_fixtures import harness as harness  # noqa: F401  (pytest fixture by import)

# 0.8.2 integration (audit int082a): needs the separate agent-native adapter wheel.
pytestmark = pytest.mark.skipif(
    S.agent_native_adapter_missing(), reason=S.AGENT_NATIVE_MISSING_REASON
)

CAPABILITIES_SCHEMA = "memfw-agent-capabilities/1"
#: The agent of the synthetic extra declarations (invented; not one of the samples).
SYNTHETIC_AGENT = "synthetic-agent"
#: The ``source`` line of the synthetic declarations; a stand-in for "this is the
#: fixture" when a test checks that a fixture was not printed.
SYNTHETIC_SOURCE = "synthetic research notes dated 2026-01-01"
#: The declaration keys the "三份样例通过校验" scenario names.
SAMPLE_FIELDS = ("schema", "verified", "verify_note", "level")

# 依据适配器包 README（packages/adapters/memfw-adapter-agent-native/README.md，
# 「Capability declarations」一节）。spec 只说「用适配器包公开的『额外声明目录』测试
# 入口加载，入口名由 design 定，写进 README」；README 写的是：
#     "To validate fixtures alongside the bundled declarations, pass
#      `memfw hook capabilities --extra-declarations-dir <directory>`."
EXTRA_DECLARATIONS_OPTION = "--extra-declarations-dir"
# 依据适配器包 README：
#     "Only direct, regular `<agent>.yaml` and `<agent>.yml` files with a matching
#      agent identifier are accepted."
EXTRA_DECLARATIONS_EXTENSIONS = (".yaml", ".yml")
EXTRA_DECLARATIONS_FILE = "{agent}.yaml"
# 依据适配器包 README："Each file is limited to 64 KiB."
EXTRA_DECLARATIONS_FILE_LIMIT = 64 * 1024


def load_extra_declarations(harness: Any, extra_dir: Path) -> tuple[list[str], dict[str, str]]:
    """How a test hands an extra declarations directory to ``memfw hook capabilities``.

    依据适配器包 README，入口是一个命令行选项：
    ``memfw hook capabilities --extra-declarations-dir <directory>``.  Returns
    the extra command-line arguments and the environment variables of the run
    (the entry point is an option, so the environment part is empty)::

        args, env = load_extra_declarations(h, extra_dir)
        proc = h.hook("capabilities", *args, env=h.env(**env))

    Everything that depends on the entry point goes through this function and
    the constants above.
    """
    assert extra_dir.is_dir(), f"test bug: {extra_dir} is not a directory"
    return [EXTRA_DECLARATIONS_OPTION, str(extra_dir)], {}


#: A complete declaration in the YAML format of the spec, with the placeholders
#: the scenarios vary (``agent`` and ``source`` exist for the README tests).
DECLARATION = """\
schema: memfw-agent-capabilities/1
agent: {agent}
verified: false
verify_note: {verify_note}
source: {source}
level: L3
capabilities:
  instruction_files: {{supported: true, files: [SYNTHETIC.md]}}
  subagents: {{supported: true}}
  hooks:
    supported: true
    config_format: null
    events:
      session_start: {{name: SessionStart, stdout_injects_context: {session_start_injects}}}
      pre_compact: {{name: null, stdout_injects_context: unknown}}
      session_end: {{name: null, stdout_injects_context: unknown}}
  skills: {{supported: true, dirs: [synthetic-skills], format: null}}
{extra_capability}"""


def _declaration(
    *,
    agent: str = SYNTHETIC_AGENT,
    session_start_injects: str = "true",
    verify_note: str = '"synthetic declaration, not verified on any machine"',
    extra_capability: str = "",
) -> str:
    """The synthetic declaration, rendered from the YAML format of the spec."""
    return DECLARATION.format(
        agent=agent,
        session_start_injects=session_start_injects,
        verify_note=verify_note,
        source=SYNTHETIC_SOURCE,
        extra_capability=extra_capability,
    )


def _fixture(text: str) -> dict[str, Any]:
    """The declaration text parsed in the test process (the fixture says what the scenario says)."""
    parsed = yaml.safe_load(text)
    assert isinstance(parsed, dict), f"test bug: the declaration is not a YAML mapping: {text!r}"
    return parsed


def _extra_dir(
    harness: Any, files: Mapping[str, str] | None = None, *, name: str = "extra-declarations"
) -> Path:
    """A new regular directory under the test's ``tmp_path`` holding ``files``.

    ``files`` maps a file name to its text; a test that needs links or other
    layout starts from the empty directory.
    """
    extra_dir = harness.tmp_path / name
    extra_dir.mkdir()
    for file_name, text in (files or {}).items():
        (extra_dir / file_name).write_text(text, encoding="utf-8")
    return extra_dir


def _capabilities_with_dir(harness: Any, extra_dir: Path, *args: object) -> S.Proc:
    """Run ``memfw hook capabilities <args>`` with ``extra_dir`` as the extra declarations."""
    extra_args, extra_env = load_extra_declarations(harness, extra_dir)
    return harness.hook("capabilities", *extra_args, *args, env=harness.env(**extra_env))


def _capabilities_with_extra(harness: Any, declaration: str, *args: object) -> S.Proc:
    """Run ``memfw hook capabilities`` with ``declaration`` loaded as an extra declaration."""
    name = EXTRA_DECLARATIONS_FILE.format(agent=SYNTHETIC_AGENT)
    extra_dir = _extra_dir(harness, {name: declaration})
    return _capabilities_with_dir(harness, extra_dir, *args)


def _json_document(proc: S.Proc) -> Any:
    """``proc.stdout`` parsed as JSON; not JSON is an assertion failure."""
    try:
        return json.loads(proc.stdout)
    except ValueError as exc:
        raise AssertionError(f"--json output is not JSON:\n{proc.explain()}") from exc


def _declarations_by_agent(document: Any) -> dict[str, list[tuple[str, dict[str, Any]]]]:
    """Every mapping of ``document`` that carries a string ``agent``, by agent name.

    The value lists ``(JSON path, mapping)`` so that a failure message can say
    where a declaration was -- or was not -- found.
    """
    found: dict[str, list[tuple[str, dict[str, Any]]]] = {}

    def walk(node: Any, path: str) -> None:
        if isinstance(node, dict):
            agent = node.get("agent")
            if isinstance(agent, str):
                found.setdefault(agent, []).append((path, node))
            for key, value in node.items():
                walk(value, f"{path}.{key}")
        elif isinstance(node, list):
            for index, item in enumerate(node):
                walk(item, f"{path}[{index}]")

    walk(document, "$")
    return found


def _assert_sample(declaration: dict[str, Any], *, agent: str, context: str) -> None:
    """What the spec fixes for each of the three shipped samples."""
    missing = [key for key in SAMPLE_FIELDS if key not in declaration]
    assert not missing, (
        f"{agent}: the declaration has no {missing} keys; its keys are {sorted(declaration)}\n"
        f"{context}"
    )
    # 每份 verified: false、verify_note 含「本机版本待 L0 核对」
    assert declaration["verified"] is False, (
        f"{agent}: verified is {declaration['verified']!r}, not false\n{context}"
    )
    note = declaration["verify_note"]
    assert isinstance(note, str) and S.VERIFY_NOTE_FRAGMENT in note, (
        f"{agent}: verify_note {note!r} does not contain {S.VERIFY_NOTE_FRAGMENT!r}\n{context}"
    )
    # 三份的 level 都是 L3
    assert declaration["level"] == "L3", (
        f"{agent}: level is {declaration['level']!r}, not 'L3'\n{context}"
    )
    assert declaration["schema"] == CAPABILITIES_SCHEMA, (
        f"{agent}: schema is {declaration['schema']!r}, not {CAPABILITIES_SCHEMA!r}\n{context}"
    )


def _assert_rejected(proc: S.Proc, reason: str) -> None:
    """Exit 1, exactly one stderr line ``error: <reason> agent=synthetic-agent``, no crash."""
    # 有不合格的声明时退出 1
    assert proc.returncode == 1, (
        f"an invalid declaration must be rejected with exit 1:\n{proc.explain()}"
    )
    # stderr 每份一行 `error: <原因词> agent=<name>`
    expected = f"error: {reason} agent={SYNTHETIC_AGENT}\n"
    assert proc.stderr == expected, (
        f"stderr must be exactly one line {expected!r}:\n{proc.explain()}"
    )
    # spec 没写 stdout：只断言它不是一个崩溃
    assert "Traceback" not in proc.stdout, f"a traceback was printed on stdout:\n{proc.explain()}"


#: 规划方裁定 Q23（2026-12-06）：声明本身不合格的原因词
#: （退出 1，每份一行 ``error: <原因词> agent=<name>``；
#: Q24 的 ``invalid_declaration`` 在 agent 值本身不合格时不带 ``agent=``）。
DECLARATION_REASONS = (
    "duplicate_agent",
    "invalid_declaration",
    "level_mismatch",
    "missing_verify_note",
    "unknown_field",
)
#: Q23：``--extra-declarations-dir`` 参数坏（不存在、不是目录、是符号链接、不可读）
#: → 用法错误，退出 2。
INVALID_DIR_STDERR = "error: invalid_declarations_dir\n"
_DECLARATION_LINE = re.compile(
    r"error: (?P<reason>[a-z_]+)(?: agent=(?P<agent>[^\s]+))?"
)


def _assert_declaration_error(
    proc: S.Proc,
    what: str,
    *,
    reasons: tuple[str, ...] = DECLARATION_REASONS,
    agent: str | None = None,
) -> None:
    """规划方裁定 Q23: a declaration that is not acceptable is a business rejection -- exit 1,
    every stderr line ``error: <原因词> agent=<name>`` with a reason word of ``reasons``
    (and ``agent=<agent>`` when ``agent`` is given)."""
    assert proc.returncode == 1, (
        f"{what} must be rejected with exit 1 (规划方裁定 Q23):\n{proc.explain()}"
    )
    lines = proc.stderr.splitlines()
    assert lines and proc.stderr.endswith("\n"), f"{what}: no stderr line:\n{proc.explain()}"
    for line in lines:
        match = _DECLARATION_LINE.fullmatch(line)
        assert match and match.group("reason") in reasons, (
            f"{what}: stderr line {line!r} is not 'error: <原因词> agent=<name>' with a reason "
            f"word of {reasons}:\n{proc.explain()}"
        )
        if agent is not None:
            assert match.group("agent") == agent, (
                f"{what}: stderr line {line!r} does not name agent={agent}:\n{proc.explain()}"
            )
    # spec 和 README 都没写 stdout：只断言它不是一个崩溃
    assert "Traceback" not in proc.stdout, f"a traceback was printed on stdout:\n{proc.explain()}"


def _assert_invalid_dir(proc: S.Proc, what: str) -> None:
    """规划方裁定 Q23: a bad ``--extra-declarations-dir`` is a usage error -- exit 2, stderr
    exactly ``error: invalid_declarations_dir`` (no ``agent=``)."""
    assert proc.returncode == 2, (
        f"{what} must be a usage error, exit 2 (规划方裁定 Q23):\n{proc.explain()}"
    )
    assert proc.stderr == INVALID_DIR_STDERR, (
        f"{what}: stderr must be exactly {INVALID_DIR_STDERR!r}:\n{proc.explain()}"
    )
    assert "Traceback" not in proc.stdout, f"a traceback was printed on stdout:\n{proc.explain()}"


def _yaml_documents(proc: S.Proc) -> list[dict[str, Any]]:
    """``proc.stdout`` parsed as a stream of YAML mappings.

    A document that is not a mapping, no document at all, or a parse error is
    an assertion failure.
    """
    try:
        parsed = list(yaml.safe_load_all(proc.stdout))
    except yaml.YAMLError as exc:
        raise AssertionError(f"text output is not YAML ({exc}):\n{proc.explain()}") from exc
    documents: list[dict[str, Any]] = []
    for document in parsed:
        kind = type(document).__name__
        assert isinstance(document, dict), (
            f"text output must consist of YAML mappings, got {kind}:\n{proc.explain()}"
        )
        documents.append(document)
    assert documents, f"text output holds no YAML document:\n{proc.explain()}"
    return documents


# ---------------------------------------------------------------------------
# 能力表声明格式 (4 scenarios)
# ---------------------------------------------------------------------------


def test_three_samples_pass_validation(harness: Any) -> None:
    """
    Requirement: 能力表声明格式
    Scenario: 三份样例通过校验
    """
    # WHEN 运行 memfw hook capabilities --json
    proc = harness.hook("capabilities", "--json")
    # THEN 退出码 0
    assert proc.returncode == 0, (
        f"the three shipped samples are valid, so the exit must be 0:\n{proc.explain()}"
    )
    # 规范缺口：三份样例都是 verified: false；print-config 对此会打一行 note，capabilities
    # 没写。按「stderr 只在拒绝时每份一行 error」读，成功时为空。
    assert proc.stderr == "", (
        f"stderr must be empty when every declaration passes:\n{proc.explain()}"
    )
    document = _json_document(proc)
    found = _declarations_by_agent(document)
    preview = json.dumps(document, ensure_ascii=False)[:1500]
    # THEN 输出含 claude-code、codex、gemini-cli 三份 ...
    # 规范缺口：输出的布局没写进 spec，所以只要求每家至少能找到一份声明（不断言恰好一份）。
    for agent in S.SAMPLE_AGENTS:
        hits = found.get(agent, [])
        assert hits, (
            f"no declaration for {agent!r} in the --json document (agents seen: {sorted(found)}); "
            f"top level is {type(document).__name__}; document starts {preview}\n{proc.explain()}"
        )
        path, declaration = hits[0]
        # ... 每份 verified: false、verify_note 含「本机版本待 L0 核对」；
        # 三份的 level 都是 L3
        _assert_sample(declaration, agent=agent, context=f"declaration at {path}\n{proc.explain()}")

    # 再跑一次不带 --json：「校验并打印声明」，所以三家的名字都在文本里
    # 规范缺口：文本输出的格式没写进 spec，只断言三个 agent 名出现。
    text = harness.hook("capabilities")
    assert text.returncode == 0, f"text output must exit 0:\n{text.explain()}"
    assert text.stderr == "", (
        f"stderr must be empty when every declaration passes:\n{text.explain()}"
    )
    for agent in S.SAMPLE_AGENTS:
        assert agent in text.stdout, f"{agent!r} missing from the text output:\n{text.explain()}"

    # 单个 --agent claude-code：退出码 0，输出里有这一家
    # 规范缺口：`--agent` 的过滤语义（只打印这一家）spec 没写，不断言别家不出现。
    one = harness.hook("capabilities", "--agent", "claude-code")
    assert one.returncode == 0, f"--agent claude-code must exit 0:\n{one.explain()}"
    assert one.stderr == "", f"stderr must be empty when the declaration passes:\n{one.explain()}"
    assert "claude-code" in one.stdout, f"claude-code missing from the output:\n{one.explain()}"


def test_level_does_not_match_capabilities(harness: Any) -> None:
    """
    Requirement: 能力表声明格式
    Scenario: 级别和能力对不上
    """
    # GIVEN 测试目录里一份声明 level: L3，但 session_start.stdout_injects_context: unknown
    # （用适配器包公开的「额外声明目录」测试入口加载）
    text = _declaration(session_start_injects="unknown")
    events = _fixture(text)["capabilities"]["hooks"]["events"]
    assert events["session_start"]["stdout_injects_context"] == "unknown", f"fixture: {text!r}"
    proc = _capabilities_with_extra(harness, text)
    # THEN 退出码 1，stderr 一行 error: level_mismatch agent=<name>
    _assert_rejected(proc, "level_mismatch")


def test_unverified_without_a_note(harness: Any) -> None:
    """
    Requirement: 能力表声明格式
    Scenario: 未核对却没写说明
    """
    # GIVEN 一份 verified: false，verify_note 为空白
    text = _declaration(verify_note='"   "')
    parsed = _fixture(text)
    assert parsed["verified"] is False and parsed["verify_note"] == "   ", f"fixture: {text!r}"
    proc = _capabilities_with_extra(harness, text)
    # THEN 退出码 1，原因词 missing_verify_note
    _assert_rejected(proc, "missing_verify_note")


def test_unknown_key(harness: Any) -> None:
    """
    Requirement: 能力表声明格式
    Scenario: 未知键
    """
    # GIVEN 一份声明的 capabilities 下多一个键 memory
    text = _declaration(extra_capability="  memory: {supported: true}\n")
    capabilities = _fixture(text)["capabilities"]
    assert capabilities["memory"] == {"supported": True}, f"fixture: {text!r}"
    proc = _capabilities_with_extra(harness, text)
    # THEN 退出码 1，原因词 unknown_field
    _assert_rejected(proc, "unknown_field")
    # THEN 不回显键名
    assert "memory" not in proc.stderr, (
        f"the unknown key name is echoed on stderr:\n{proc.explain()}"
    )


# ---------------------------------------------------------------------------
# Tests of the requirement body that link to no scenario
# ---------------------------------------------------------------------------


def test_unknown_agent_is_a_usage_error(harness: Any) -> None:
    """From the body of the ``能力表声明格式`` requirement: ``--agent`` 不存在时退出 2.

    The reason word is ``unknown_agent`` (a usage error of the tool command).
    """
    proc = harness.hook("capabilities", "--agent", "no-such-agent")
    assert proc.returncode == 2, (
        f"an unknown agent must be a usage error (exit 2):\n{proc.explain()}"
    )
    expected = "error: unknown_agent\n"
    assert proc.stderr == expected, (
        f"stderr must be exactly one line {expected!r}:\n{proc.explain()}"
    )
    assert "Traceback" not in proc.stdout, f"a traceback was printed on stdout:\n{proc.explain()}"


def test_extra_declaration_entry_point_control(harness: Any) -> None:
    """Device control, linked to no scenario: the extra-declaration entry point works.

    With a *valid* synthetic declaration loaded, ``--agent synthetic-agent`` is
    a known agent whose declaration passes (exit 0).  Without the entry point
    the same run is ``unknown_agent`` (exit 2); the three rejection scenarios
    can only be read once this control is green.
    """
    text = _declaration()
    parsed = _fixture(text)
    start = parsed["capabilities"]["hooks"]["events"]["session_start"]
    assert start["stdout_injects_context"] is True and parsed["level"] == "L3", f"fixture: {text!r}"
    proc = _capabilities_with_extra(harness, text, "--agent", SYNTHETIC_AGENT)
    assert proc.returncode == 0, (
        f"a valid extra declaration must be known and pass (exit 0, not unknown_agent 2):\n"
        f"{proc.explain()}"
    )
    assert proc.stderr == "", f"stderr must be empty when the declaration passes:\n{proc.explain()}"
    assert SYNTHETIC_AGENT in proc.stdout, (
        f"{SYNTHETIC_AGENT!r} missing from the output:\n{proc.explain()}"
    )


# ---------------------------------------------------------------------------
# What the spec leaves to design and the adapter package README states instead:
# packages/adapters/memfw-adapter-agent-native/README.md, "Capability
# declarations".  No scenario covers these sentences, so every docstring quotes
# the sentence it checks and nothing beyond that sentence is asserted -- in
# particular no reason word, which the README does not give.
# ---------------------------------------------------------------------------


def test_same_agent_declared_twice_is_an_error(harness: Any) -> None:
    """From the adapter package README (the spec has no scenario for it).

    "An agent declared twice ... is an error."  The file name has to match the
    agent, so the pair ``<agent>.yaml`` / ``<agent>.yml`` is the way to declare
    one synthetic agent twice.
    """
    # GIVEN 额外声明目录里 synthetic-agent.yaml 和 synthetic-agent.yml 是同一份合法声明
    files = {f"{SYNTHETIC_AGENT}{ext}": _declaration() for ext in EXTRA_DECLARATIONS_EXTENSIONS}
    extra_dir = _extra_dir(harness, files)
    assert sorted(path.name for path in extra_dir.iterdir()) == sorted(files), "test bug: fixture"
    # WHEN 不按 agent 过滤 THEN 是错误
    # 规划方裁定 Q23：duplicate_agent，退出 1，`error: duplicate_agent agent=<name>`
    _assert_declaration_error(
        _capabilities_with_dir(harness, extra_dir),
        "the same agent declared twice",
        reasons=("duplicate_agent",),
        agent=SYNTHETIC_AGENT,
    )
    # WHEN --agent synthetic-agent THEN 仍是错误，两份都没有被打出来
    proc = _capabilities_with_dir(harness, extra_dir, "--agent", SYNTHETIC_AGENT)
    _assert_declaration_error(
        proc,
        "the same agent declared twice (--agent)",
        reasons=("duplicate_agent",),
        agent=SYNTHETIC_AGENT,
    )
    assert SYNTHETIC_SOURCE not in proc.stdout, (
        f"a declaration of the doubled agent was printed although it is an error:\n{proc.explain()}"
    )


def test_replacing_a_bundled_declaration_is_an_error(harness: Any) -> None:
    """From the adapter package README (the spec has no scenario for it).

    "An agent declared twice, including an attempt to replace a bundled
    declaration, is an error."
    """
    for ext in EXTRA_DECLARATIONS_EXTENSIONS:
        # GIVEN 一份 agent: claude-code 的合成声明，文件名 claude-code.yaml / claude-code.yml
        text = _declaration(agent="claude-code")
        assert _fixture(text)["agent"] == "claude-code", f"fixture: {text!r}"
        extra_dir = _extra_dir(harness, {f"claude-code{ext}": text}, name=f"replace-{ext[1:]}")
        for args in ((), ("--agent", "claude-code")):
            proc = _capabilities_with_dir(harness, extra_dir, *args)
            what = f"a fixture that replaces the bundled declaration (claude-code{ext})"
            # 规划方裁定 Q23：替换随包声明 = 同一 agent 声明两次 → duplicate_agent，退出 1
            _assert_declaration_error(
                proc, f"{what}, args {args}", reasons=("duplicate_agent",), agent="claude-code"
            )
            # 替换没有生效：合成声明没有被打出来
            assert SYNTHETIC_SOURCE not in proc.stdout, (
                f"{what}: the fixture was printed although the attempt is an error:\n"
                f"{proc.explain()}"
            )


def test_symlinked_declarations_directory_is_rejected(harness: Any) -> None:
    """From the adapter package README (the spec has no scenario for it).

    "The directory and those files cannot be symbolic links."
    """
    # GIVEN 一个装着合法声明的常规目录，和一个指向它的符号链接
    name = EXTRA_DECLARATIONS_FILE.format(agent=SYNTHETIC_AGENT)
    real = _extra_dir(harness, {name: _declaration()}, name="real-declarations")
    link = harness.tmp_path / "linked-declarations"
    link.symlink_to(real, target_is_directory=True)
    assert link.is_symlink() and link.is_dir(), f"test bug: {link} is not a link to a directory"
    # 对照：按真实路径传入时通过
    control = _capabilities_with_dir(harness, real, "--agent", SYNTHETIC_AGENT)
    assert control.returncode == 0, f"control: the real directory must pass:\n{control.explain()}"
    # WHEN 把链接当额外声明目录 THEN 被拒
    proc = _capabilities_with_dir(harness, link, "--agent", SYNTHETIC_AGENT)
    # 规划方裁定 Q23：目录参数是符号链接 → 用法错误，退出 2，`error: invalid_declarations_dir`
    _assert_invalid_dir(proc, "an extra declarations directory that is a symbolic link")
    assert SYNTHETIC_SOURCE not in proc.stdout, (
        f"the declaration behind the symbolic link was printed although the link is rejected:"
        f"\n{proc.explain()}"
    )


def test_symlinked_declaration_file_is_rejected(harness: Any) -> None:
    """From the adapter package README (the spec has no scenario for it).

    "The directory and those files cannot be symbolic links."
    """
    # GIVEN 一份合法声明放在目录外；额外声明目录里只有指向它的符号链接 synthetic-agent.yaml
    name = EXTRA_DECLARATIONS_FILE.format(agent=SYNTHETIC_AGENT)
    text = _declaration()
    outside = harness.tmp_path / "outside"
    outside.mkdir()
    (outside / name).write_text(text, encoding="utf-8")
    extra_dir = _extra_dir(harness)
    link = extra_dir / name
    link.symlink_to(outside / name)
    assert link.is_symlink(), f"test bug: {link} is not a symbolic link"
    # WHEN THEN 被拒，链接后面的声明没有被打出来
    proc = _capabilities_with_dir(harness, extra_dir, "--agent", SYNTHETIC_AGENT)
    # 规划方裁定 Q23：目录里的声明文件不合格 → 声明错误，退出 1（原因词裁定没点名：只要求属于
    # 声明错误的五个词之一，见报告「需规划方决定」）
    _assert_declaration_error(proc, "a declaration file that is a symbolic link")
    assert SYNTHETIC_SOURCE not in proc.stdout, (
        f"the declaration behind the symbolic link was printed although the link is rejected:"
        f"\n{proc.explain()}"
    )
    # 对照：同一份内容作为常规文件放进目录就通过
    regular = _extra_dir(harness, {name: text}, name="regular-declarations")
    control = _capabilities_with_dir(harness, regular, "--agent", SYNTHETIC_AGENT)
    assert control.returncode == 0, f"control: the regular file must pass:\n{control.explain()}"


def test_agent_identifier_must_match_the_file_name(harness: Any) -> None:
    """From the adapter package README (the spec has no scenario for it).

    "Only direct, regular ``<agent>.yaml`` and ``<agent>.yml`` files with a
    matching agent identifier are accepted."
    """
    # GIVEN 文件名是 synthetic-agent.yaml / .yml，文件里的 agent 却是 other-synthetic-agent
    declared = "other-synthetic-agent"
    text = _declaration(agent=declared)
    assert _fixture(text)["agent"] == declared, f"fixture: {text!r}"
    for ext in EXTRA_DECLARATIONS_EXTENSIONS:
        file_name = f"{SYNTHETIC_AGENT}{ext}"
        extra_dir = _extra_dir(harness, {file_name: text}, name=f"mismatch-{ext[1:]}")
        # WHEN THEN 被拒，声明没有按任何一个名字被打出来
        proc = _capabilities_with_dir(harness, extra_dir)
        # 规划方裁定 Q23：声明错误，退出 1（原因词同上，裁定没点名）
        _assert_declaration_error(
            proc, f"an identifier that does not match the file name ({file_name})"
        )
        assert SYNTHETIC_SOURCE not in proc.stdout, (
            f"the mismatched declaration {file_name} was printed:\n{proc.explain()}"
        )


def test_declaration_file_over_64_kib_is_rejected(harness: Any) -> None:
    """From the adapter package README (the spec has no scenario for it).

    "Each file is limited to 64 KiB."  The same valid declaration padded with
    one comment line: one KiB below the limit passes (the control), one KiB
    above it is an error.  Both sizes lie clearly on one side of the limit, so
    the test does not take a side on whether exactly 64 KiB is allowed.
    """
    name = EXTRA_DECLARATIONS_FILE.format(agent=SYNTHETIC_AGENT)

    def padded(size: int) -> tuple[Path, S.Proc]:
        """``(file, capabilities run on its directory)``: the declaration plus a comment.

        The file is ``size`` bytes in all.
        """
        text = _declaration()
        content = f"{text}#{'x' * (size - len(text.encode('utf-8')) - 2)}\n"
        assert _fixture(content) == _fixture(text), "test bug: the comment changes the declaration"
        directory = _extra_dir(harness, {name: content}, name=f"size-{size}")
        file = directory / name
        actual = file.stat().st_size
        assert actual == size, f"test bug: {file} is {actual} bytes, not {size}"
        return file, _capabilities_with_dir(harness, directory, "--agent", SYNTHETIC_AGENT)

    # 对照：补到限额下一 KiB 仍通过
    _, control = padded(EXTRA_DECLARATIONS_FILE_LIMIT - 1024)
    assert control.returncode == 0, (
        f"control: a declaration within the 64 KiB limit must pass:\n{control.explain()}"
    )
    # WHEN 文件超过 64 KiB THEN 被拒
    _, proc = padded(EXTRA_DECLARATIONS_FILE_LIMIT + 1024)
    # 规划方裁定 Q23：声明错误，退出 1（原因词同上，裁定没点名）
    _assert_declaration_error(proc, "a declaration file over 64 KiB")
    assert SYNTHETIC_SOURCE not in proc.stdout, (
        f"the oversized declaration was printed although it is rejected:\n{proc.explain()}"
    )


def test_json_output_is_an_array(harness: Any) -> None:
    """From the adapter package README (the spec has no scenario for it).

    "With ``--json`` the output is an array, also when filtered by ``--agent``."
    """
    # WHEN 运行 memfw hook capabilities --json THEN 文档是一个数组
    proc = harness.hook("capabilities", "--json")
    assert proc.returncode == 0, f"capabilities --json must exit 0:\n{proc.explain()}"
    document = _json_document(proc)
    assert isinstance(document, list), (
        f"--json must print an array, got {type(document).__name__}:\n{proc.explain()}"
    )
    found = _declarations_by_agent(document)
    for agent in S.SAMPLE_AGENTS:
        assert found.get(agent), (
            f"no declaration for {agent!r} in the array (agents seen: {sorted(found)}):"
            f"\n{proc.explain()}"
        )
    # WHEN 再按 --agent 过滤 THEN 仍是数组
    one = harness.hook("capabilities", "--json", "--agent", "claude-code")
    assert one.returncode == 0, (
        f"capabilities --json --agent claude-code must exit 0:\n{one.explain()}"
    )
    filtered = _json_document(one)
    assert isinstance(filtered, list), (
        f"--json filtered by --agent must still print an array, got {type(filtered).__name__}:"
        f"\n{one.explain()}"
    )
    assert _declarations_by_agent(filtered).get("claude-code"), (
        f"no declaration for 'claude-code' in the filtered array:\n{one.explain()}"
    )


def test_default_output_is_a_yaml_document_per_declaration(harness: Any) -> None:
    """From the adapter package README (the spec has no scenario for it).

    "The default output is a YAML document per declaration."
    """
    # WHEN 不带 --json THEN 每份随包声明恰好是一个 YAML 文档
    proc = harness.hook("capabilities")
    assert proc.returncode == 0, f"capabilities must exit 0:\n{proc.explain()}"
    agents = [document.get("agent") for document in _yaml_documents(proc)]
    for agent in S.SAMPLE_AGENTS:
        assert agents.count(agent) == 1, (
            f"{agent!r} must be exactly one YAML document, the documents carry {agents}:"
            f"\n{proc.explain()}"
        )


def test_fixture_declarations_are_not_used_for_print_config(harness: Any) -> None:
    """From the adapter package README (the spec has no scenario for it).

    "Fixture declarations are never used to generate configurations."  So a
    fixture agent does not exist for ``print-config``, and what the
    ``print-config`` requirement states for an agent that does not exist
    applies: exit 2 (``unknown_agent``), one stderr line, empty stdout.
    """
    # 对照：这份 fixture 对 capabilities 是已知、合格的
    proc = _capabilities_with_extra(harness, _declaration(), "--agent", SYNTHETIC_AGENT)
    assert proc.returncode == 0, (
        f"control: the fixture must be a known, passing agent of capabilities:\n{proc.explain()}"
    )
    # WHEN 对 fixture agent 运行 print-config THEN 同不存在的 agent
    config = harness.hook("print-config", "--agent", SYNTHETIC_AGENT)
    assert config.returncode == 2, (
        f"a fixture agent must be unknown to print-config (exit 2):\n{config.explain()}"
    )
    assert config.stdout == "", (
        f"print-config generated a configuration for a fixture agent:\n{config.explain()}"
    )
    expected = "error: unknown_agent\n"
    assert config.stderr == expected, (
        f"stderr must be exactly one line {expected!r}:\n{config.explain()}"
    )


# ---------------------------------------------------------------------------
# 规划方裁定 Q23–Q26（2026-12-06）
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("kind", ["missing", "regular-file", "unreadable"])
def test_bad_extra_declarations_dir_is_a_usage_error(harness: Any, kind: str) -> None:
    """规划方裁定 Q23: ``--extra-declarations-dir`` that does not exist, is not a directory or
    cannot be read is a usage error: exit 2, one line ``error: invalid_declarations_dir``
    (the symbolic-link case is ``test_symlinked_declarations_directory_is_rejected``).
    """
    target = harness.tmp_path / f"bad-declarations-{kind}"
    if kind == "regular-file":
        target.write_text(_declaration(), encoding="utf-8")
    elif kind == "unreadable":
        target.mkdir()
        (target / EXTRA_DECLARATIONS_FILE.format(agent=SYNTHETIC_AGENT)).write_text(
            _declaration(), encoding="utf-8"
        )
        target.chmod(0)
        S.assert_inaccessible(target)  # the premise, not a false red under root
    try:
        proc = harness.hook("capabilities", EXTRA_DECLARATIONS_OPTION, str(target))
        _assert_invalid_dir(proc, f"an extra declarations directory that is {kind}")
        assert SYNTHETIC_SOURCE not in proc.stdout, proc.explain()
    finally:
        if kind == "unreadable":
            target.chmod(0o700)


@pytest.mark.parametrize(
    "agent",
    [
        pytest.param("bad agent", id="space"),
        pytest.param("Synthetic-Agent", id="uppercase"),
        pytest.param("operator", id="reserved-operator"),
        pytest.param("any", id="reserved-any"),
    ],
)
def test_agent_value_is_validated_like_an_app_name(harness: Any, agent: str) -> None:
    """规划方裁定 Q24: the ``agent`` value goes through the server's app-name check, and the
    reserved names ``operator`` / ``any`` are refused too.  Exit 1, exactly one stderr line
    ``error: invalid_declaration`` -- this one case without ``agent=`` (the untrusted name is
    not echoed); never skipped silently.  The file name matches the value, so the value is
    the only defect.
    """
    text = _declaration(agent=f'"{agent}"')
    assert _fixture(text)["agent"] == agent, f"fixture: {text!r}"
    extra_dir = _extra_dir(harness, {f"{agent}.yaml": text})
    proc = _capabilities_with_dir(harness, extra_dir)
    assert proc.returncode == 1, (
        f"agent {agent!r} must be rejected with exit 1 (规划方裁定 Q24):\n{proc.explain()}"
    )
    assert proc.stderr == "error: invalid_declaration\n", (
        f"agent {agent!r}: stderr must be exactly 'error: invalid_declaration' without agent= "
        f"(规划方裁定 Q24):\n{proc.explain()}"
    )
    assert SYNTHETIC_SOURCE not in proc.stdout, (
        f"the declaration with agent {agent!r} was printed although it is rejected:\n"
        f"{proc.explain()}"
    )


def test_agent_filter_does_not_hide_a_bad_declaration(harness: Any) -> None:
    """规划方裁定 Q25: every loaded declaration is validated before ``--agent`` filters the
    output; one bad declaration makes ``capabilities --agent claude-code`` exit 1 and its
    ``error:`` line is still written.
    """
    proc = _capabilities_with_extra(
        harness, _declaration(session_start_injects="unknown"), "--agent", "claude-code"
    )
    assert proc.returncode == 1, (
        f"--agent claude-code with a bad loaded declaration must exit 1 (规划方裁定 Q25):\n"
        f"{proc.explain()}"
    )
    assert f"error: level_mismatch agent={SYNTHETIC_AGENT}" in proc.stderr.splitlines(), (
        f"the error line of the bad declaration is missing (规划方裁定 Q25):\n{proc.explain()}"
    )


@pytest.mark.parametrize(
    ("old", "new"),
    [
        pytest.param("    config_format: null\n", "    config_format: no-such-template\n",
                     id="config-format"),
        pytest.param("format: null}", "format: no-such-projection}", id="skills-format"),
    ],
)
def test_unknown_format_name_is_an_invalid_declaration(harness: Any, old: str, new: str) -> None:
    """规划方裁定 Q26: ``config_format`` must be a template name of the adapter package or
    ``null``, ``skills.format`` a registered projection format name or ``null``; anything
    else is ``invalid_declaration agent=<name>``, exit 1 (no new reason word; the key is not
    echoed).  The control with ``null`` is ``test_extra_declaration_entry_point_control``.
    """
    base = _declaration()
    assert base.count(old) == 1, f"test bug: {old!r} is not in the declaration once"
    text = base.replace(old, new)
    assert _fixture(text) != _fixture(base), "test bug: the replacement changed nothing"
    proc = _capabilities_with_extra(harness, text)
    _assert_rejected(proc, "invalid_declaration")
    assert "no-such" not in proc.stderr, f"the bad value is echoed:\n{proc.explain()}"

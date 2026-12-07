# Native agent hooks for memfw

Install the optional `memfw-adapter-agent-native` distribution alongside memfw
to use `memfw hook capabilities` and `memfw hook print-config`. The adapter
validates capability declarations and prints configuration examples. It never
reads or changes an agent's settings.

To build the optional wheel from a source checkout, run

```sh
uv build --wheel ./packages/adapters/memfw-adapter-agent-native
```

```sh
memfw hook capabilities --json
memfw hook print-config --agent claude-code --root '/path/to/vault' --example merge
```

All three bundled declarations are provisional (本机版本待 L0 核对). Check
the installed version and confirm the named event, input session identifier,
and stdout behavior before enabling each hook.

| Agent | Where the printed fragment goes | What to check in L0 |
| --- | --- | --- |
| Claude Code | The `hooks` object in user or project `settings.json` | Confirm plain-text SessionStart injection, `session_id`, and the behavior of PreCompact and SessionEnd before enabling either. [Claude Code hooks reference](https://code.claude.com/docs/en/hooks) |
| Codex | The `hooks` object in user or project `hooks.json` | Confirm that hooks are enabled for the installed version, pass its hook trust review, and check SessionStart injection, `session_id`, PreCompact, and SessionEnd. [Codex hooks reference](https://learn.chatgpt.com/docs/hooks) |
| Gemini CLI | The `hooks` object in user or project `settings.json` | The reference requires JSON with `hookSpecificOutput.additionalContext` for SessionStart. The memfw command currently emits plain text, so the fragment needs a compatible wrapper before use. Confirm the installed version, `session_id`, and the available pre-compaction and end events. [Gemini CLI hooks reference](https://geminicli.com/docs/hooks/reference/) |

Replace the literal `<vault>` in the generated command or supply `--root`
when printing. Use `--memfw-bin` to name the executable if the agent's PATH
cannot resolve `memfw`. The command runs with a two-second memfw timeout.
Framework timeout fields use seconds for Claude Code and Codex, and
milliseconds for Gemini CLI. `--include-unverified` previews named events
whose stdout behavior is still unknown. The end event queues an ingest
request for a future consumer.

Before changing any settings, list the exact edits and get maintainer
confirmation. Append the new handlers and preserve the existing
`UserPromptSubmit` → `codegraph prompt-hook` handler. The `merge` output
illustrates that layout with synthetic settings. On Gemini CLI the
`UserPromptSubmit` entry is illustrative and is outside the documented event
list. Review each event against the installed agent before copying the
relevant handlers.

If a runtime hook degrades, inspect `degraded.jsonl` under the configured
`--state-dir`, `MEMFW_HOOK_STATE_DIR`, or `$XDG_STATE_HOME/memfw/hooks` in
precedence order. The fallback directory is `~/.local/state/memfw/hooks`.
Remove the memfw hook entries to disable the integration.

## Capability declarations

The packaged YAML files use `memfw-agent-capabilities/1`. The CLI validates
the allowed keys and recomputes the level from hook and subagent capabilities.
With `--json` the output is an array, also when filtered by `--agent`. The
default output is a YAML document per declaration.

To validate fixtures alongside the bundled declarations, pass
`memfw hook capabilities --extra-declarations-dir <directory>`. Every direct
regular `<agent>.yaml` or `<agent>.yml` file is validated before `--agent`
filters the printed list. The directory and those files cannot be symbolic
links. Each file is limited to 64 KiB. An agent declared twice, including an
attempt to replace a bundled declaration, is an error. Fixture declarations
are never used to generate configurations.

`agent` uses the server app-name rule and must already be canonical
(lowercase, no surrounding space). `operator` and `any` are reserved. A bad
agent token exits 1 with `error: invalid_declaration` and does not echo the
token. `hooks.config_format` must be one of the packaged template names
(`claude-code`, `codex`, `gemini-cli`) or null. `skills.format` must be a
format this package registers (`SKILL.md`) or null.

Exit codes for `capabilities` and `print-config`. Each condition is one stderr line. Several invalid declarations print several lines, then the command exits 1:

| Exit | Line | When |
| --- | --- | --- |
| 0 | empty, or the unverified note | The loaded declarations are valid. `print-config` adds `note: unverified capabilities (本机版本待 L0 核对)` when `verified` is false. |
| 1 | `error: duplicate_agent agent=<name>` | The same agent appears twice. |
| 1 | `error: invalid_declaration agent=<name>` | The declaration is not valid, and `<name>` is a canonical agent token. |
| 1 | `error: invalid_declaration` | The agent token itself is not canonical. The token is not printed. |
| 1 | `error: missing_verify_note agent=<name>` | `verified` is false and `verify_note` is missing or blank. |
| 1 | `error: unknown_field agent=<name>` | A key is outside the declaration schema. |
| 1 | `error: level_mismatch agent=<name>` | `level` does not match the capabilities. |
| 1 | `error: no_hooks` | `print-config` was asked for a declaration with no printable hooks. |
| 1 | `error: invalid_template` | A packaged template cannot be read. |
| 2 | `error: bad_args` | The command line is malformed, including a blank `--extra-declarations-dir` value. |
| 2 | `error: unknown_agent` | No loaded declaration matches `--agent`, or `print-config` was given an agent that is not bundled. |
| 2 | `error: invalid_declarations_dir` | `--extra-declarations-dir` is missing, not a directory, a symbolic link, or not readable. |
| 2 | `error: adapter_missing` | The adapter distribution is not installed. memfw prints this before the adapter runs. |

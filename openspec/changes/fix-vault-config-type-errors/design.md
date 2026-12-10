# fix-vault-config-type-errors design

## Problem

`Repository._validate_config_mapping` checks every `vault.yaml` read: `read_config()`, `configure()`, the runtime and MCP readers, the hooks and the conversation service. Three of its checks raised a Python exception instead of `IntegrityError` for some value types (present since v0.1.0):

- `budget_mode` and `budget_scope`: the membership test `value not in {...}` hashes the value, so a list or a mapping (a YAML sequence or mapping, `!!omap`, `!!pairs`) raised `TypeError: unhashable type`. Its text differs between Python versions. A YAML `!!set` was already the key's error: set membership retries a set as a frozenset.
- `knowledge_protection_boost`: an integer too large for a float passed the type and sign checks, then `math.isfinite` raised `OverflowError`.

The command boundaries catch `MemfwError`, so an invalid scalar (`budget_mode: nope`, `knowledge_protection_boost: .inf`) is reported, but most of them do not catch these two exceptions. With such a file, 49 of 111 CLI invocations in a survey of every command that takes `--root` (among them `memfw add`, `update` and `delete`) printed a traceback and exited 1, `memfw conversations sessions` printed the exception class, MCP tools returned the raw exception text, MCP `tools/list` failed with a JSON-RPC internal error, and the hooks reported `internal` instead of `vault_unreadable` for the boost.

## Change

Only the validator changes, and only on these error paths:

- `budget_mode` / `budget_scope`: a value that is not a string is refused with the key's existing message before the membership test. No non-string value was ever accepted (none equals `body`, `total`, `hot` or `all`), so only the exception type changes.
- `knowledge_protection_boost`: an `OverflowError` from `math.isfinite` means the value has no finite float, so it is refused with the key's existing message. This is the rule of `memfw.tiers.table._is_finite_number`: an integer has a finite float value when its magnitude is below 2^1024 - 2^970 (the first integer that rounds to infinity). A non-negative integer below that limit, such as 10^308, is still accepted.

Every entry keeps its own way of presenting a configuration error (Click usage error, `error: <message>`, fixed codes such as `graph_health_failed`, MCP error text). A malformed type now produces exactly the output of an invalid scalar of the same key, and the output for values that were already refused does not change.

## Alternatives

- Catching `TypeError`/`OverflowError` at each command boundary: dozens of CLI commands, the MCP gateway and the hooks; a new entry would be exposed again. The shared validator is the one place every reader passes through.
- One new unified error code: it would change the output for values that are already refused today.
- A precomputed integer limit, as in `tiers/table.py`: either a second copy of that private constant or an import of it across layers. Catching the `OverflowError` of the conversion itself gives the same boundary without either.
- Clamping a large integer to the largest float: silently changes the configured value.

## Switch

None. A switch would live in the same `vault.yaml` that fails validation, and it could only turn an error back into a crash. A document that passes validation reads byte for byte as before.

## Failure and recovery

The change adds no state and no I/O. A file with such a value is refused by every reader, as an invalid scalar already was; the operator fixes the value and reruns. A value the validator accepts is returned as the same object, unchanged.

## Not changed (recorded)

- Some commands print a traceback for an invalid scalar too, because they do not catch `IntegrityError` (for example `fsck`, `consolidate`, `privacy legacy-default`, `privacy new-default`, `log compact`, `budget show`, `budget configure`, `tiers run`, `tiers plan`, `attach reown`, `attach proxy budget`). They now treat a malformed type the same way; their boundary is a separate defect.
- Errors that do not come from the value type: an `attachments_blob_root` or an `attachments_roots` directory of the form `~<unknown user>/...` raises `RuntimeError` from `Path.expanduser()`; a NUL in such a path raises `ValueError` (from `Path.expanduser()` for a `~` path, even without `attachments_roots`; from `Path.resolve()` for an `attachments_roots` directory, or for an absolute blob root when roots are configured). Only through the Python API, not from a `vault.yaml` file or `configure()`: a lone surrogate in such a path (`UnicodeEncodeError`) and an `attachments_roots` name key of more than 4300 digits (`ValueError`).

## Tests

- `tests/test_vault_config_type_errors.py`: the three values through `read_config()` and `configure()` (nothing written); every collection shape for both budget keys; integers around the float limit, checked against the tier table rule; a property test that every key the validator reads (including the attachment, `mcp` and `tier_decay` keys and their mapping keys) with lists, mappings, sets, `!!omap`, out-of-range integers, NaN, infinities, booleans, null, the empty string, `!!binary`, timestamps and dates either returns or raises `IntegrityError`, as Python values and as YAML read through `read_config()`; valid documents are returned unchanged and invalid scalars keep their messages.
- `tests/test_vault_config_type_errors_cli.py`: `memfw add`, `update`, `conversations list` and `search`, `memfw hook session-start`, MCP `tools/list` and `memory_search` (plain and `--fleet-compat`) and `memfw graph health` give the same stdout, stderr and exit code (or MCP responses) for each malformed value as for the same key's invalid scalar, without Python error text, and leave memories and the event log unchanged.

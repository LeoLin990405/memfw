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

Attachment paths (release audit V-3, the same validator): `validate_attachment_config` (`attachments/store.py`) and `validate_roots_config` (`attachments/locations.py`) expand (`Path.expanduser()`) and resolve (`Path.resolve()`) `attachments_blob_root` and each `attachments_roots` directory; the blob root is resolved only when `attachments_roots` is set. All present since v0.4.0:

- `~<name>/...` for a user that does not exist raised `RuntimeError` (`~memfw-blobs` is `~/memfw-blobs` without its slash);
- a NUL or a lone surrogate raised `ValueError` (from `expanduser()` when it is in `~<name>`, from `resolve()` otherwise; the text differs between Python versions);
- on Python 3.11 and 3.12 a symlink loop raised `RuntimeError`, and on Python 3.11 a symlink chain too deep to follow raised `RecursionError` (a `RuntimeError`), which `read_config()` reported as `嵌套过深`;
- an `attachments_roots` name that is an integer too long for decimal text (a long hexadecimal key in `vault.yaml`, or a Python value) made the name error itself raise `ValueError`.

Each path case is now the key's error for a relative path (`attachments_blob_root must be an absolute or ~-prefixed path`, `attachments_roots.<name> must be an absolute or ~-prefixed path`), raised where the exception was raised, so every other document still stops at the same first refused check. `expand_configured_path` and `_resolved` (`locations.py`) return `None` instead of raising, and the `raise IntegrityError` lines stay in the validators, so the source excerpt of a command that prints a traceback shows no exception name. Only the path's own failures are converted: `~` and `~/...` fail to expand only on a host without a home directory, and the default blob root (no `attachments_blob_root`) lies under the home directory, so those errors are the host's and propagate as before. The long integer name keeps the existing name message, with the name in hexadecimal (which has no digit limit) instead of its repr.

## Alternatives

- Catching `TypeError`/`OverflowError` at each command boundary: dozens of CLI commands, the MCP gateway and the hooks; a new entry would be exposed again. The shared validator is the one place every reader passes through.
- One new unified error code: it would change the output for values that are already refused today.
- A precomputed integer limit, as in `tiers/table.py`: either a second copy of that private constant or an import of it across layers. Catching the `OverflowError` of the conversion itself gives the same boundary without either.
- Clamping a large integer to the largest float: silently changes the configured value.
- V-3 in `_validate_config_mapping` alone, catching around `validate_attachment_config`: the message names the key and the root, so the validator would have to repeat the order of the attachment checks to learn which path failed. The checks that already own those messages convert their own failures instead.
- Refusing every path with a NUL up front: the blob root is resolved only when `attachments_roots` is set, so an absolute or `~/` blob root with a NUL passes validation today without roots; refusing it always would change the answer for such a document.

## Switch

None. A switch would live in the same `vault.yaml` that fails validation, and it could only turn an error back into a crash. A document that passes validation reads byte for byte as before.

## Failure and recovery

The change adds no state and no I/O. A file with such a value is refused by every reader, as an invalid scalar already was; the operator fixes the value and reruns. A value the validator accepts is returned as the same object, unchanged.

## Not changed (recorded)

- Some commands print a traceback for an invalid scalar too, because they do not catch `IntegrityError` (for example `fsck`, `consolidate`, `privacy legacy-default`, `privacy new-default`, `log compact`, `budget show`, `budget configure`, `tiers run`, `tiers plan`, `attach reown`, `attach proxy budget`). They now treat a malformed type and an unusable attachment path the same way; their boundary is a separate defect (CHANGELOG Known issues, release audit V-2, planned for 0.8.3).
- An absolute or `~/` blob root with a NUL is still accepted when `attachments_roots` is not set, because it is not resolved then; `memfw attach add` then prints Python's one-line error for the NUL, whose text depends on the Python version (as before). On Python 3.11 and 3.12 a symlink loop at the default blob root (no `attachments_blob_root`) still raises from the validator when `attachments_roots` is set, and on a host without a home directory `~`, `~/...` and the default blob root still raise: that is the state of the host, not of the file (CHANGELOG Known issues).

## Tests

- `tests/test_vault_config_type_errors.py`: the three values through `read_config()` and `configure()` (nothing written); every collection shape for both budget keys; integers around the float limit, checked against the tier table rule; a property test that every key the validator reads (including the attachment, `mcp` and `tier_decay` keys and their mapping keys) with lists, mappings, sets, `!!omap`, out-of-range integers, NaN, infinities, booleans, null, the empty string, `!!binary`, timestamps and dates either returns or raises `IntegrityError`, as Python values and as YAML read through `read_config()`; valid documents are returned unchanged and invalid scalars keep their messages.
- `tests/test_vault_config_type_errors_cli.py`: `memfw add`, `update`, `conversations list` and `search`, `memfw hook session-start`, MCP `tools/list` and `memory_search` (plain and `--fleet-compat`) and `memfw graph health` give the same stdout, stderr and exit code (or MCP responses) for each malformed value as for the same key's invalid scalar, without Python error text, and leave memories and the event log unchanged.
- V-3, in the same two files: the attachment paths through `read_config()` and `configure()` (lone surrogates included) against the key's relative path; Python values including lone surrogates; a symlink loop, and a symlink chain too deep to follow (in a child process), refused where Python raised and accepted later as before; a root name too long to print, from Python and from a hexadecimal key in `vault.yaml`; a property test over every attachment position; usable forms (`~/`, `~<existing user>/`, absolute, bare `~`) returned unchanged and the existing attachment errors (including which check comes first) unchanged; a host without a home directory and a loop at the default blob root still raise; `memfw add`, `conversations list`, `memfw hook session-start` and MCP (plain and `--fleet-compat`, which must start and answer) the same as for the relative path.

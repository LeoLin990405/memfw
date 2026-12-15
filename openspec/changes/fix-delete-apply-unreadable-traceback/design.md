# design: fix-delete-apply-unreadable-traceback

> Base: `v0.8.2` (`4438e615a4101b458a3a5213ad396710e2806d48`), delivered onto `STAGING_BASE` (`d1d53cbb57bf02298bd5df034d9d397e98890189`).
> Epistemic tags: `[FACT]` = verified from source or D0/delivered runs; `[DESIGN]` = design choice/trade-off; `[UNVERIFIED]` = out-of-scope or not directly run.

## 1. 五问设计说明

### 1.1 要解决什么问题？不改会怎样？

1. `[FACT]` Calling `memfw delete <id> --apply` enters `cli.py:delete` -> `Repository.delete` (`@_serialized` in `src/memfw/storage/transactions.py`) -> `self._tree_fingerprint()` before writing `.pending.json`.
2. `[FACT]` In `v0.8.2`, `_tree_fingerprint()` calls `path.is_file()` on every entry from `sorted(self.root.rglob("*"))`, then reads bytes via `read_vault_yaml_bytes(self.root)` or `path.read_bytes()`. It only catches `FileNotFoundError` on `*.tmp` and any `OSError` under `concepts/` (recording `b"unreadable"`). Any other `OSError` propagates out of `_serialized` and out of `cli.py:delete` (which only catches `ConfigFlagError` and `MemfwError`), printing a ~65-line Rich/Typer traceback containing source file paths and the vault file's absolute path, and exiting with code `1`.
3. `[FACT]` Python 3.11 and Python 3.14 also disagree on entries whose metadata (`stat`) cannot be read (e.g., a symlink pointing into a `0000` directory, or an entry inside a `0444` directory without `+x`): on Python 3.11 `Path.is_file()` raises `PermissionError` (65-line traceback, exit `1`), whereas on Python 3.14 `Path.is_file()` returns `False` and the delete succeeds (exit `0`).
4. Consequence if unchanged: although failure is fail-closed (no `.pending.json` written, vault unchanged), it violates the CLI privacy invariant (leaking vault and source paths in a traceback) and produces inconsistent results across Python 3.11 and 3.14 on the exact same vault.

### 1.2 方案与取舍

`[DESIGN]` **Chosen approach (Option A)**:

- In `src/memfw/storage/transactions.py`:
  - Define `VaultUnreadableError(OSError)` with `super().__init__("vault_unreadable")`. Leaving `self.filename` unset keeps `exc.filename is None` and `str(exc) == "vault_unreadable"` (explicitly setting `self.filename = None` on `OSError` causes CPython's `OSError.__str__` to format `"[Errno None] None: None"`).
  - In `_tree_fingerprint()`, wrap `path.is_file()` in `try/except OSError: regular = False` so metadata-unreadable entries are skipped consistently on Python 3.11 and 3.14.
  - When reading file content outside `concepts/` raises `OSError` (other than `FileNotFoundError` on `*.tmp`), record an `unreadable` flag inside the `except OSError` block and execute `raise VaultUnreadableError() from None` **after** exiting the `except` block. Raising outside the active `except` handler ensures `exc.__cause__ is None` and `exc.__context__ is None`, preventing any chained exception or traceback formatter from leaking the underlying path.
- In `src/memfw/cli.py:delete`:
  - Catch `VaultUnreadableError` **before** `except MemfwError`: print `"error: vault_unreadable"` to `stderr` and `raise typer.Exit(2) from None`.
- **No switch**: only the failure presentation and Python 3.11 metadata-unreadable parity change; clean paths remain byte-identical.

**Rejected alternatives**:

- *Option B (fail with `vault_unreadable` on metadata-unreadable entries too)*: would turn deletions that already succeed on Python 3.14 in `v0.8.2` into failures, while `0000` directories are still silently skipped by `Path.rglob("*")`.
- *Option C (skip unreadable regular-file contents too)*: weakens transaction concurrency detection by omitting readable-metadata regular files from the fingerprint.
- *Option D (`except OSError` in `cli.py:delete`)*: would mask post-commit or unrelated `OSError`s as `vault_unreadable`.
- *Inheriting from `MemfwError`*: other commands catch `MemfwError` and render a multi-line `typer.BadParameter` usage error, changing their contract. Subclassing `OSError` preserves existing `except OSError` handlers (e.g., `_projection_fail`) while staying outside `except MemfwError`.

### 1.3 请求、数据流与状态边界

```text
memfw delete <id> --dry-run
  -> _repo(root) -> tombstone_check_enabled() -> repository.get(id) -> JSON stdout (no _serialized, no _tree_fingerprint)

memfw delete <id> --apply
  -> _repo(root)                       # open_vault(): checks vault.yaml/events.jsonl existence
  -> tombstone_check_enabled()          # read_config() -> read_vault_yaml().checked_config(); 0000 vault.yaml fails here with config_error (exit 2)
  -> _delete_cascade_warning()          # empty failure set if delete aborts before cascade
  -> repository.delete(id) [@_serialized]
       -> _locked()                     # acquires thread + file lock (.memfw.lock)
       -> _tree_fingerprint()           # BEFORE .pending.json write
            -> rglob("*")               # 0000 dirs silently skipped by rglob
            -> try path.is_file() except OSError -> False (dangling/metadata-unreadable skipped)
            -> read_vault_yaml_bytes / path.read_bytes()
                 -> *.tmp FileNotFoundError -> skipped
                 -> concepts/* OSError      -> b"unreadable"
                 -> other OSError           -> exit except block, raise VaultUnreadableError() from None
       -> .pending.json atomic write -> delete + cascade -> unlink .pending.json
  -> cli.py except VaultUnreadableError -> stderr: "error: vault_unreadable\n", exit 2
```

No new persistent state is added. On `VaultUnreadableError`, `.pending.json` is never created and neither the vault nor derived stores are modified.

### 1.4 可能失败点、检测与恢复

| Failure mode | Detection | Handling / Recovery |
|---|---|---|
| Existing code catches `PermissionError` on `_tree_fingerprint` | `grep` across `src/` + full suite | Audited: 0 `except PermissionError` on `_tree_fingerprint` chain (see §3). |
| File becomes unreadable *after* baseline fingerprint (during `except BaseException:` rollback check at `transactions.py:115-116`, `transactions.py:108` in `v0.8.2`) | Out of scope for this change | `.pending.json` remains and user runs `memfw recover` after fixing permissions; CLI `delete` still exits 2 without path leak if `VaultUnreadableError` escapes. |
| Persistent `0000` file outside `concepts/` | CLI prints `error: vault_unreadable`, exit 2 | Operator restores file permissions (`chmod 0644`) and retries `memfw delete --apply`. |
| Unchanged other write commands (`add`, `update`, `forget run`) hit unreadable file | D0 / delivered probes | They still print a traceback (known issue), now ending in `VaultUnreadableError: vault_unreadable` without vault path in the exception message. |

### 1.5 测试与验证边界

- **Proved**:
  - `VaultUnreadableError` properties (`OSError` subclass, not `MemfwError`, `str == "vault_unreadable"`, `filename is None`, `__cause__ is None`, `__context__ is None`) in Python 3.14 and 3.11.
  - Canon TDD regression on both Python 3.14 and 3.11 for all content-unreadable, metadata-unreadable, guard (`0000` dir, dangling symlink, `concepts/` `0000`, `*.tmp` `FileNotFoundError`), permission recovery, `vault.yaml` `0000`, `--dry-run` with unreadable sibling, and unreadable + nonexistent id cases, verifying zero `.pending.json` and unchanged vault + derived sha256 snapshots.
  - Byte-for-byte parity against `v0.8.2` (`4438e615`) on clean `--apply`, `--dry-run`, nonexistent id, `0000` dir, dangling symlink, `concepts/` `0000`, `vault.yaml` `0000`, and (vs `v0.8.2` py3.14) metadata-unreadable entries.
  - Acceptance suites (`delete_cascade` with `MEMFW_DELETE_CASCADE_STRICT=1` and G3 minimax r6 `ce214e6a`) on both Python 3.14 and 3.11, `ruff`, `mypy`, and full `pytest` run on Python 3.14.
- **Not changed / not proved**:
  - Other write commands (`add`, `update`, `forget run --action hard --apply`) and `read_vault` entrypoints keep their existing error handling (recorded in D0/delivered tables).
  - Unreadability occurring *after* the baseline `_tree_fingerprint()` call is not handled as a single-line recovery case.

## 2. Python 3.14 vs Python 3.11 Root Cause (`[FACT]`)

In CPython 3.11 (`Lib/pathlib.py`), `Path.is_file()` calls `self.stat()` and catches `OSError`, suppressing only `_IGNORED_ERRNOS = (ENOENT, ENOTDIR, EBADF, ELOOP)` and re-raising `EACCES` (`PermissionError`). In CPython 3.14 (`Lib/pathlib/__init__.py`), `Path.is_file()` delegates to `os.path.isfile()`, which suppresses all `OSError`s and returns `False`. Thus, entries whose `stat()` fails with `EACCES` (such as a symlink targeting a file inside a `0000` directory, or an entry inside a `0444` directory without `+x`) raised `PermissionError` at `path.is_file()` on `v0.8.2` Python 3.11 while returning `False` (skipping cleanly) on `v0.8.2` Python 3.14. Confirmed by D0 measurements below.

## 3. D0 实测表与偏离节 (`偏离`)

### 3.1 D0 vs Delivered Measurement Table (`[FACT]`, non-root, synthetic vault)

| Case (`delete <id> --apply` unless noted) | `v0.8.2` py3.14 | `v0.8.2` py3.11 | Delivered py3.14 | Delivered py3.11 | Snapshot / `.pending.json` |
|---|---|---|---|---|---|
| `memories/m-keep.md` `0000` | rc=1, 65L Traceback (`PermissionError`, path) | rc=1, 65L Traceback (`PermissionError`, path) | rc=2, 1L `error: vault_unreadable`, stdout `""` | rc=2, 1L `error: vault_unreadable`, stdout `""` | Unchanged, no `.pending.json` |
| `attachments/data.bin` `0000` | rc=1, 65L Traceback (`PermissionError`, path) | rc=1, 65L Traceback (`PermissionError`, path) | rc=2, 1L `error: vault_unreadable`, stdout `""` | rc=2, 1L `error: vault_unreadable`, stdout `""` | Unchanged, no `.pending.json` |
| `attachments/link.bin` -> external `0000` file | rc=1, 65L Traceback (`PermissionError`, path) | rc=1, 65L Traceback (`PermissionError`, path) | rc=2, 1L `error: vault_unreadable`, stdout `""` | rc=2, 1L `error: vault_unreadable`, stdout `""` | Unchanged, no `.pending.json` |
| `attachments/` `0000` dir (with file inside) | rc=0, `Deleted m-del; rollback is unavailable` | rc=0, `Deleted m-del; rollback is unavailable` | rc=0 (byte-identical) | rc=0 (byte-identical) | Deleted cleanly |
| `attachments/dangling.bin` -> missing path | rc=0, `Deleted m-del; rollback is unavailable` | rc=0, `Deleted m-del; rollback is unavailable` | rc=0 (byte-identical) | rc=0 (byte-identical) | Deleted cleanly |
| `attachments/link.bin` -> file in external `0000` dir | rc=0, `Deleted m-del; rollback is unavailable` | rc=1, 65L Traceback at `path.is_file()` | rc=0 (byte-identical to `v0.8.2` py3.14) | rc=0 (byte-identical to `v0.8.2` py3.14) | Deleted cleanly |
| `attachments/` `0444` (r-- without x, file inside) | rc=0, `Deleted m-del; rollback is unavailable` | rc=1, 65L Traceback at `path.is_file()` | rc=0 (byte-identical to `v0.8.2` py3.14) | rc=0 (byte-identical to `v0.8.2` py3.14) | Deleted cleanly |
| `concepts/c-alpha.md` `0000` | rc=0, `Deleted m-del; rollback is unavailable` | rc=0, `Deleted m-del; rollback is unavailable` | rc=0 (byte-identical) | rc=0 (byte-identical) | Deleted cleanly |
| `vault.yaml` `0000` | rc=2, 5L Typer `Invalid value: config_error` | rc=2, 5L Typer `Invalid value: config_error` | rc=2 (byte-identical) | rc=2 (byte-identical) | Unchanged, no `.pending.json` |
| `memories/m-keep.md` `0000` + `delete m-nonexist --apply` | rc=1, 65L Traceback (`PermissionError`, path) | rc=1, 65L Traceback (`PermissionError`, path) | rc=2, 1L `error: vault_unreadable`, stdout `""` | rc=2, 1L `error: vault_unreadable`, stdout `""` | Unchanged, no `.pending.json` |
| Clean `delete m-del --apply` | rc=0, `Deleted m-del; rollback is unavailable` | rc=0, `Deleted m-del; rollback is unavailable` | rc=0 (byte-identical) | rc=0 (byte-identical) | Deleted cleanly |
| Clean `delete m-del --dry-run` | rc=0, JSON `{"memory_id": "m-del", "action": "hard_delete", "body_bytes": 8}` | rc=0, same JSON | rc=0 (byte-identical) | rc=0 (byte-identical) | Unchanged |
| Clean `delete m-nonexist --apply` | rc=2, 5L Typer `Invalid value: Memory not found: m-nonexist` | rc=2, same 5L | rc=2 (byte-identical) | rc=2 (byte-identical) | Unchanged |

### 3.2 Other Commands & Q1 `read_vault` Entrypoints (Recorded Only, Unchanged Error Handling)

| Entrypoint & Condition | `v0.8.2` py3.14 | `v0.8.2` py3.11 | Delivered py3.14 | Delivered py3.11 |
|---|---|---|---|---|
| `memfw add` (`m-keep.md` `0000`) | rc=1, 63L Traceback (`PermissionError`, path) | rc=1, 63L Traceback (`PermissionError`, path) | rc=1, 38L Traceback (`VaultUnreadableError: vault_unreadable`) | rc=1, 38L Traceback (`VaultUnreadableError: vault_unreadable`) |
| `memfw update m-del` (`m-keep.md` `0000`) | rc=1, 64L Traceback (`PermissionError`, path) | rc=1, 64L Traceback (`PermissionError`, path) | rc=1, 37L Traceback (`VaultUnreadableError: vault_unreadable`) | rc=1, 37L Traceback (`VaultUnreadableError: vault_unreadable`) |
| `memfw forget run --policy fifo --action hard --apply` (`m-keep.md` `0000`) | rc=1, 73L Traceback at `repository.list()` (`PermissionError`, path) | rc=1, 73L Traceback at `repository.list()` | rc=1, 72L Traceback at `repository.list()` (`PermissionError`, path) | rc=1, 72L Traceback at `repository.list()` |
| `memfw forget run --policy fifo --action hard --apply` (`attachments/data.bin` `0000`, `max-count=1`) | rc=1, 87L Traceback (`PermissionError`, path) | rc=1, 87L Traceback (`PermissionError`, path) | rc=1, 60L Traceback (`VaultUnreadableError: vault_unreadable`) | rc=1, 60L Traceback (`VaultUnreadableError: vault_unreadable`) |
| `memfw recover --apply` (`m-keep.md` `0000`, no pending) | rc=0, `{"reconciled_memory_ids": []}` | rc=0, `{"reconciled_memory_ids": []}` | rc=0, `{"reconciled_memory_ids": []}` | rc=0, `{"reconciled_memory_ids": []}` |
| `graph rebuild` on read-only vault (`0555`), `m-keep.md` `0000` (Q1) | rc=2, `error: [Errno 13] Permission denied: '<path>'` | rc=2, `error: [Errno 13] Permission denied: '<path>'` | rc=2, `error: vault_unreadable` | rc=2, `error: vault_unreadable` |
| `graph rebuild` on read-only vault (`0555`), symlink into `0000` dir (Q1) | rc=0, JSON output | rc=2, `error: [Errno 13] Permission denied: '<path>'` | rc=0, JSON output | rc=0, JSON output |
| `corroboration rebuild` on read-only vault (`0555`), `m-keep.md` `0000` (Q1) | rc=2, `error: [Errno 13] Permission denied: '<path>'` | rc=2, `error: [Errno 13] Permission denied: '<path>'` | rc=2, `error: vault_unreadable` | rc=2, `error: vault_unreadable` |
| `corroboration rebuild` on read-only vault (`0555`), symlink into `0000` dir (Q1) | rc=0, JSON output | rc=2, `error: [Errno 13] Permission denied: '<path>'` | rc=0, JSON output | rc=0, JSON output |

### 3.3 偏离 (Deviations & Investigations)

1. **`except PermissionError` audit across `src/`**: `rg -n "PermissionError" src/` found two `except PermissionError:` blocks (`src/memfw/attachments/proxies.py:550` in `_lease_holder_alive` probing `os.kill(pid, 0)`, and `src/memfw/working/store.py:126` in `_pid_alive` probing `os.kill(pid, 0)`) and one `isinstance(error, PermissionError)` check (`src/memfw/storage/derived_read.py:75` for cascade/residue reads of derived stores). None of these lie on the `_tree_fingerprint()` call chain.
2. **`vault.yaml` `0000` path**: `_repo(root)` (`cli.py:2109-2118` -> `open_vault()`) only checks file existence. The next call in `delete`, `repository.tombstone_check_enabled()` (`cli.py:2610` -> `repository.py:289-292` -> `self.read_config()` at `:257-260`), calls `read_vault_yaml(self.root).checked_config()` before `_validate_config_mapping(...)` runs, raising `VaultYamlReadError("config_unreadable", "config_error")` -> Typer `BadParameter("config_error")`, exit code `2` (byte-identical to `v0.8.2`), never reaching `_serialized` or `_tree_fingerprint()`.
3. **Unreadable file + nonexistent `memory_id` simultaneously**: `delete m-nonexist --apply` with `memories/m-keep.md` set to `0000` produces `error: vault_unreadable` on `stderr` (`stdout` empty, exit code `2`) on both Python 3.14 and Python 3.11. Reason: `@_serialized` computes `baseline = self._tree_fingerprint()` before `Repository.delete()` checks whether `memory_id` exists.
4. **Q1 (`read_vault` entrypoints)**: Per waived Q1 ruling, `local_data.read_vault` callers (`memfw graph rebuild` and `memfw corroboration rebuild` when the vault lock file cannot be opened on a read-only vault) share `_tree_fingerprint()`. Their own error handling (`cli.py:_projection_fail`, catching `(MemfwError, ..., OSError)`) is not modified. Because `VaultUnreadableError` is an `OSError` with `str(exc) == "vault_unreadable"` and metadata-unreadable entries are skipped uniformly, on a read-only vault: (a) a content-unreadable file outside `concepts/` changes their stderr from `error: [Errno 13] Permission denied: '<path>'` to `error: vault_unreadable` (exit `2`), and (b) a metadata-unreadable entry on Python 3.11 changes from `error: [Errno 13] ...` (exit `2`) to succeeding (`rc=0`), matching Python 3.14.
5. **Interaction with `tests/test_fingerprint_tmp_race.py:59`**: `test_a_non_tmp_file_that_vanishes_mid_walk_still_raises` asserts `pytest.raises(FileNotFoundError)` when a non-`*.tmp` file (`stray.bin`) vanishes mid-walk (`Path.read_bytes()` raises `FileNotFoundError`). Because `_tree_fingerprint()` now converts all non-`*.tmp`, non-`concepts/` content-read `OSError`s (including `FileNotFoundError`) into `VaultUnreadableError(OSError)` so `delete --apply` cannot leak a path-bearing traceback, that test raises `VaultUnreadableError` instead of `FileNotFoundError`. `tests/test_fingerprint_tmp_race.py` is outside this card's allowed write paths (`tests/test_delete_unreadable_*.py`), so it is left untouched and recorded as an integration question (`Q2`).
6. **Other deviations**: None (`无`).

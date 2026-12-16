"""Goldens of the delete_unreadable suite, recorded on v0.8.2.

Recorded 2026-12-15 with ``delerr_capture.py`` against ``v0.8.2``
(commit 4438e615a4101b458a3a5213ad396710e2806d48, ``memfw --version`` ->
``memfw 0.8.2``), on macOS / APFS as a non-root user, once with CPython
3.14.8 and once with CPython 3.11.16, in the environment delerr_support pins
(COLUMNS=80, UTF-8 stdio, isolated HOME).

* Every key in GOLDENS was identical on both interpreters, except the two in
  PY314_ONLY.
* PY314_ONLY: on v0.8.2 with py3.11 these two constructions end in a Python
  traceback (exit code 1).  The spec (requirement 2) takes the v0.8.2 / py3.14
  output as the common expectation of both interpreters, so the values below
  are the py3.14 recording.

The values are the raw program output, pasted verbatim; nothing was edited.
"""

from __future__ import annotations

_DELETED = {
    "rc": 0,
    "stdout": "Deleted m-del; rollback is unavailable\n",
    "stderr": "",
}

GOLDENS: dict[str, dict[str, object]] = {
    # Scenario 10: delete m-del --dry-run, then delete m-del --apply, same vault.
    "plain_dry_run": {
        "rc": 0,
        "stdout": '{"memory_id": "m-del", "action": "hard_delete", "body_bytes": 35}\n',
        "stderr": "",
    },
    "plain_apply": dict(_DELETED),
    # Scenario 11: delete m-nonexist --apply.
    "nonexistent_apply": {
        "rc": 2,
        "stdout": "",
        "stderr": (
            "Usage: memfw delete [OPTIONS] {memory_id}\n"
            "Try 'memfw delete --help' for help.\n"
            "╭─ Error ──────────────────────────────────────────────────────────────────────╮\n"
            "│ Invalid value: Memory not found: m-nonexist                                  │\n"
            "╰──────────────────────────────────────────────────────────────────────────────╯\n"
        ),
    },
    # Scenario 3: m-keep 0000 -> delete (fails) -> chmod back -> delete again.
    "after_restore_apply": dict(_DELETED),
    # Scenario 4: concepts/c-alpha.md 0000.
    "concept_0000_apply": dict(_DELETED),
    # Scenario 7: attachments/ 0000.
    "dir_0000_apply": dict(_DELETED),
    # Scenario 8: attachments/dangling.bin -> a path that does not exist.
    "dangling_apply": dict(_DELETED),
    # Scenario 5 (py3.14 recording): attachments/link.bin -> outside/locked/inner.bin,
    # locked/ 0000.
    "link_into_locked_dir_apply": dict(_DELETED),
    # Scenario 6 (py3.14 recording): attachments/ 0444 holding one file.
    "read_only_dir_apply": dict(_DELETED),
}

#: Keys whose v0.8.2 value is the py3.14 recording (py3.11 printed a traceback).
PY314_ONLY = frozenset({"link_into_locked_dir_apply", "read_only_dir_apply"})

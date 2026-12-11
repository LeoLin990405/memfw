"""Capture the closed-state vault key (delete.cascade_derived: false).

Requirement: vault key 使用规范化后的真实路径（仅开关开启）
Scenario: 开关关闭时 key 与基线相同

With the switch off the vault key must be computed exactly as the baseline
computed it, from the path the caller spelled.  This module runs the scenario
with a non-canonical spelling (the directory on disk is MemVault, the commands
are given MEMVAULT) and records what a baseline run has to reproduce.

The key VALUE itself cannot be pinned in a golden file: it is a digest of the
vault path, and every sandbox lives under its own temporary root, so two runs
of one commit print two different keys (measured).  What is recorded instead:

* key_rules: which spelling of the path reproduces the observed key;
* one_key_names_every_store: the bm25s key directory, the corroboration
  projection and the usage projection are all named by that one key;
* corroboration_meta: what the projection recorded about its vault path;
* steps: the normalised stdout, stderr and exit code of every step;
* derived_dir_exists: whether a derived-store registry directory was written.

Two things are deliberately not recorded, both measured on the baseline:

* the bm25s build step's stdout and stderr.  Its stdout carries a fingerprint
  that moves with the key, and its stderr carries third-party noise that
  differs between interpreters: jieba SyntaxWarning lines on 3.14 and not on
  3.11, a wall-clock "Loading model cost" line and a host temp cache path on
  both.  The step's exit code and the parts of its JSON that do not move are
  recorded instead.
* the literal key directory and file names, for the reason above.

The sandbox root is resolved before the vault is created, so the record does not
depend on whether the caller's temporary root contains a symlink.

Importable (the tests use capture_closed_state_key) and runnable, so the
golden file can be regenerated from any commit:

    python closed_state_key_capture.py > closed-state-key-golden.json

Run it on the BASELINE to produce the golden, then let the suite compare every
other commit against it.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path
from typing import Any

from delete_cascade_support import (
    FIXED_NOW,
    FIXED_SEED,
    TARGET_ID,
    Sandbox,
    capture_step,
    create_usage_db,
)

#: The name the vault directory really has on disk.
REAL_NAME = "MemVault"
#: The spelling the commands are given.
SPELLED_NAME = "MEMVAULT"

HEX = "0123456789abcdef"


def _sha24(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()[:24]


def _names(directory: Path) -> list[str]:
    if not directory.is_dir():
        return []
    return sorted(path.name for path in directory.iterdir())


def _stdout_json(run: Any) -> dict[str, Any]:
    """The JSON object a command printed on stdout, or an empty dict."""

    try:
        payload = json.loads(run.out)
    except (json.JSONDecodeError, TypeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def key_rule_facts(key: str, spelled: Path, real: Path) -> dict[str, bool]:
    """Which spelling of the vault path reproduces the observed key."""

    return {
        "equals_sha256_of_spelled": key == _sha24(str(spelled)),
        "equals_sha256_of_spelled_absolute": key == _sha24(str(Path(spelled).absolute())),
        "equals_sha256_of_spelled_realpath": key == _sha24(os.path.realpath(str(spelled))),
        "equals_sha256_of_real_vault": key == _sha24(str(real)),
        "equals_sha256_of_real_vault_realpath": key == _sha24(os.path.realpath(str(real))),
    }


def corroboration_meta(db: Path) -> dict[str, Any]:
    """What the corroboration projection recorded about its vault path."""

    recorded: str | None = None
    try:
        connection = sqlite3.connect("file:" + str(db) + "?mode=ro", uri=True)
    except sqlite3.Error:
        return {"records_vault_path": False, "vault_path": None}
    try:
        row = connection.execute(
            "SELECT value FROM meta WHERE key = 'vault_path'"
        ).fetchone()
        if row is not None:
            recorded = str(row[0])
    except sqlite3.Error:
        recorded = None
    finally:
        connection.close()
    return {"records_vault_path": recorded is not None, "vault_path": recorded}


def capture_closed_state_key(sandbox: Sandbox) -> dict[str, Any]:
    """Run the closed-state key scenario and return a comparable record."""

    kw = {"now": FIXED_NOW, "seed": FIXED_SEED}
    # The sandbox root is resolved before the vault is created.  pytest's
    # tmp_path is already resolved and tempfile's is not, and the baseline key
    # rule resolves symlinks, so leaving the root as given made the record
    # depend on who created the sandbox (measured: the same commit recorded
    # equals_sha256_of_spelled false standalone and true under pytest).
    root = Path(os.path.realpath(str(sandbox.root)))
    real = root / REAL_NAME
    sandbox.vault = real
    sandbox.init_vault(**kw)
    sandbox.add_target_and_control(**kw)
    sandbox.set_cascade(False)
    spelled = root / SPELLED_NAME

    related_db = real / ".memfw-related.sqlite"
    catalog_db = real / "catalog.sqlite3"

    steps: list[dict[str, Any]] = []
    steps.append(
        {
            "step": "memory-related-build",
            **capture_step(
                sandbox.memfw(
                    "memory-related-build",
                    "-r",
                    str(spelled),
                    "--related-db",
                    str(related_db),
                    **kw,
                ),
                sandbox,
            ),
        }
    )
    steps.append(
        {
            "step": "catalog-build",
            **capture_step(
                sandbox.memfw("catalog", "build", "--root", str(spelled), **kw), sandbox
            ),
        }
    )
    corroboration_run = sandbox.memfw("corroboration", "rebuild", "-r", str(spelled), **kw)
    assert corroboration_run.rc == 0, f"corroboration rebuild 失败：{corroboration_run}"
    steps.append(
        {"step": "corroboration-rebuild", **capture_step(corroboration_run, sandbox)}
    )
    corroboration = Path(corroboration_run.json()["path"])
    key = corroboration.name.split(".")[0]
    usage = sandbox.usage_path(corroboration)
    create_usage_db(usage)

    built = sandbox.bm25s("build", "--vault", str(spelled))
    built_json = _stdout_json(built)
    index_dir = str(built_json.get("index_dir", ""))

    steps.append(
        {
            "step": "delete",
            **capture_step(
                sandbox.memfw("delete", TARGET_ID, "-r", str(spelled), "--apply", **kw),
                sandbox,
            ),
        }
    )
    docs = sandbox.bm25s_docs()
    assert len(docs) == 1, f"应当恰好一个 bm25s 构建：{docs}"
    steps.append(
        {
            "step": "forget-residue",
            **capture_step(
                sandbox.memfw(
                    "forget",
                    "residue",
                    TARGET_ID,
                    "-r",
                    str(spelled),
                    "--related-db",
                    str(related_db),
                    "--catalog-db",
                    str(catalog_db),
                    "--bm25s-manifest",
                    str(docs[0]),
                    **kw,
                ),
                sandbox,
            ),
        }
    )

    cache = sandbox.home / ".local" / "share" / "memfw"
    meta = corroboration_meta(corroboration)
    meta["vault_path_is_the_spelled_one"] = meta["vault_path"] == str(spelled)
    meta.pop("vault_path", None)

    return {
        "steps": steps,
        "bm25s_build": {
            "rc": built.rc,
            "stdout_is_json": bool(built_json),
            "change_event_documents": built_json.get("change_event_documents"),
            "documents": built_json.get("documents"),
            "memory_documents": built_json.get("memory_documents"),
            "provider": built_json.get("provider"),
            "skipped": built_json.get("skipped"),
            "vault_documents_considered": built_json.get("vault_documents_considered"),
            "index_dir_named_by_the_key": Path(index_dir).name == key,
        },
        "key_shape": {
            "length": len(key),
            "lowercase_hex": all(char in HEX for char in key),
        },
        "key_rules": key_rule_facts(key, spelled, real),
        "one_key_names_every_store": {
            "bm25s_key_dirs": _names(cache / "adapters" / "bm25s") == [key],
            "corroboration_files": _names(cache / "corroboration") == [key + ".sqlite3"],
            "usage_files": _names(cache / "usage") == [key + ".sqlite3"],
        },
        "corroboration_meta": meta,
        "derived_dir_exists": sandbox.derived_registry_dir().exists(),
    }


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="closed-state-key.") as raw:
        # Resolved, like pytest's tmp_path: an unresolved root would leave a
        # /private<ROOT> fragment in the masked paths (measured).
        root = Path(os.path.realpath(raw)) / "sandbox"
        record = capture_closed_state_key(Sandbox(root))
    sys.stdout.write(json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

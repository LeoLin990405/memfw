#!/usr/bin/env python3
# ruff: noqa: E501
"""Record the 14-query non-CJK parity golden of this suite for the ref on PYTHONPATH.

    python record_parity.py <out.json> [--arm NAME] [--keep]

The script is **not** a test: it builds the suite's golden vault twice (in two
different directories), runs the parity requests with the setting unset and
with the setting explicitly `off`, checks that all runs agree, and writes the
digests.  `--arm` only names the recording in the output file.

Nothing outside the temporary directory is read or written; HOME/XDG are
redirected into it and every `MEMFW_*` / proxy variable is removed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import _cjk_env as cjk_env  # noqa: E402
import _cjk_matrix as cjk_matrix  # noqa: E402
import _cjk_surface as surface  # noqa: E402
import _cjk_vault as cjk_vault  # noqa: E402


def _scrub_process_environment() -> None:
    for name in list(os.environ):
        if name in cjk_env.PROXY_VARS or (name.startswith("MEMFW_") and name not in cjk_env.KEEP_VARS):
            os.environ.pop(name, None)


def _record(root: Path, *, setting: str | None) -> tuple[dict[str, dict[str, object]], dict[str, object]]:
    vault = root / "golden"
    env = cjk_env.child_env(cjk_env.fake_home(root))
    cjk_vault.build_vault(vault, list(cjk_vault.GOLDEN_MEMORIES), env=env)
    if setting is None:
        os.environ.pop(cjk_env.SETTING_ENV, None)
    else:
        os.environ[cjk_env.SETTING_ENV] = setting
    matrix = cjk_matrix.run_parity(vault)
    surface.assert_trigram_index(vault)
    facts = {
        "tokenizer": surface.meta_value(vault, "fts_tokenizer"),
        "sections": surface.count_sections(vault),
        "notes": surface.count_notes(vault),
    }
    return matrix, facts


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("output")
    parser.add_argument("--arm", default="parity")
    parser.add_argument("--keep", action="store_true", help="keep the temporary vaults")
    arguments = parser.parse_args()

    _scrub_process_environment()
    os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
    cjk_vault.assert_spec_vault_shape()

    with tempfile.TemporaryDirectory(prefix="cjk-parity-") as first, tempfile.TemporaryDirectory(
        prefix="cjk-parity-"
    ) as second:
        unset_a, facts_a = _record(Path(first), setting=None)
        off_a, _ = _record(Path(first) / "again", setting="off")
        unset_b, _ = _record(Path(second), setting=None)

    problems = []
    problems += [f"unset != off: {item}" for item in cjk_matrix.compare(unset_a, off_a)]
    problems += [f"run1 != run2: {item}" for item in cjk_matrix.compare(unset_a, unset_b)]
    if problems:
        print("金样录制不确定，不能使用:", file=sys.stderr)
        for item in problems[:20]:
            print("  " + item, file=sys.stderr)
        return 2

    payload = {
        "arm": arguments.arm,
        "env": cjk_matrix.env_key(),
        "tokenizer": facts_a["tokenizer"],
        "sections": facts_a["sections"],
        "notes": facts_a["notes"],
        "requests": len(unset_a),
        "matrix": unset_a,
    }
    Path(arguments.output).write_text(
        json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True) + "\n", encoding="utf-8"
    )
    print(
        f"recorded arm={arguments.arm} env={payload['env']} requests={payload['requests']} "
        f"sections={payload['sections']} notes={payload['notes']} tokenizer={payload['tokenizer']}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

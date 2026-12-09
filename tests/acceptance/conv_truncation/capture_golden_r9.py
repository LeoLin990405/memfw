"""Capture the round-9 golden values on the v0.8.1 release (``c2dfd5b3``).

Run with the interpreter of a v0.8.1 checkout, from any directory::

    <v0.8.1-tree>/.venv/bin/python -I capture_golden_r9.py OUT.py

It writes ``golden_r9_v081.py``: the inputs and the v0.8.1 outputs of

- the closed state: ``vault.yaml`` written by ``Repository.init()`` on an empty
  directory and ``repr(Repository.read_config())`` of that vault;
- I15: for each input ``vault.yaml`` whose money reaches ``conversations.options``
  by a merge / alias, ``repr(read_config())`` and the bytes of ``vault.yaml``
  after each of the three write-back paths (``memfw privacy new-default
  shared``, ``memfw budget configure --max-count 7 --apply``,
  ``Repository.ensure_vault_id()``; the random id is replaced by
  ``VAULT_ID_PLACEHOLDER``).

Regenerate only when the spec changes -- never to make a test pass.  This file
is not collected by pytest (no ``test_`` prefix).
"""

from __future__ import annotations

import re
import subprocess
import sys
import tempfile
from pathlib import Path

#: ``vault.yaml`` inputs for I15 (synthetic; base_url never contacted).
I15_INPUTS: dict[str, str] = {
    # Audit #8's I15 trigger: both prices merged in by ``<<: *defaults``.
    "merge-defaults": (
        "x-defaults: &defaults\n"
        "  price_in_per_mtok: 0.27\n"
        "  price_out_per_mtok: 1.10\n"
        "schema_version: 1\n"
        "conversation_share:\n"
        "  enabled: true\n"
        "conversations:\n"
        "  backend: memfw_adapter_deepseek:factory\n"
        "  cloud: true\n"
        "  options:\n"
        "    <<: *defaults\n"
        "    base_url: http://127.0.0.1:9/v1\n"
        "    max_run_cost_usd: 10\n"
    ),
    # The price node carries an anchor that another key references.
    "shared-anchor": (
        "schema_version: 1\n"
        "conversation_share:\n"
        "  enabled: true\n"
        "conversations:\n"
        "  backend: memfw_adapter_deepseek:factory\n"
        "  cloud: true\n"
        "  options:\n"
        "    base_url: http://127.0.0.1:9/v1\n"
        "    price_in_per_mtok: &p 0.27\n"
        "    price_out_per_mtok: 1.10\n"
        "    max_run_cost_usd: '10'\n"
        "zz-ref: *p\n"
    ),
    # I14 route: the whole options mapping is an alias.
    "options-alias": (
        "x-o: &o\n"
        "  base_url: http://127.0.0.1:9/v1\n"
        "  price_in_per_mtok: 0.27\n"
        "  price_out_per_mtok: 017\n"
        "  max_run_cost_usd: '10'\n"
        "schema_version: 1\n"
        "conversation_share:\n"
        "  enabled: true\n"
        "conversations:\n"
        "  backend: memfw_adapter_deepseek:factory\n"
        "  cloud: true\n"
        "  options: *o\n"
    ),
    # I14 route: the root mapping merges in the conversations block.
    "root-merge": (
        "x-r: &r\n"
        "  conversations:\n"
        "    backend: memfw_adapter_deepseek:factory\n"
        "    cloud: true\n"
        "    options:\n"
        "      base_url: http://127.0.0.1:9/v1\n"
        "      price_in_per_mtok: 0x10\n"
        "      price_out_per_mtok: 1.10\n"
        "      max_run_cost_usd: 10\n"
        "<<: *r\n"
        "schema_version: 1\n"
        "conversation_share:\n"
        "  enabled: true\n"
    ),
}

WRITE_PATHS = ("privacy", "budget", "vault-id")
VAULT_ID_PLACEHOLDER = "00000000-0000-4000-8000-000000000000"
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def write_back(vault: Path, path: str) -> None:
    """Run one write-back path on ``vault`` (raises on failure).

    The CLI paths run the ``memfw`` console script of the interpreter under
    test in a child process (``python -m memfw.cli`` would only import it)."""
    from memfw.core.repository import Repository

    if path == "vault-id":
        Repository(vault).ensure_vault_id()
        return
    argv = {
        "privacy": ["privacy", "new-default", "shared"],
        "budget": ["budget", "configure", "--max-count", "7", "--apply"],
    }[path]
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            str(Path(sys.executable).parent / "memfw"),
            *argv,
            "--root",
            str(vault),
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if proc.returncode != 0:
        raise RuntimeError((path, proc.returncode, proc.stdout[-500:], proc.stderr[-1500:]))


def fresh_vault(base: Path, text: str | None) -> Path:
    from memfw.core.repository import Repository

    base.mkdir(parents=True)
    Repository(base).init()
    if text is not None:
        (base / "vault.yaml").write_text(text, encoding="utf-8")
    return base


def normalise(text: str) -> str:
    return _UUID.sub(VAULT_ID_PLACEHOLDER, text)


def capture() -> dict[str, object]:
    from memfw.core.repository import Repository

    out: dict[str, object] = {}
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        empty = root / "empty"
        empty.mkdir()
        Repository(empty).init()
        out["INIT_VAULT_YAML"] = (empty / "vault.yaml").read_bytes()
        out["INIT_READ_CONFIG"] = repr(Repository(empty).read_config())
        read: dict[str, str] = {}
        after: dict[str, dict[str, bytes]] = {}
        for name, text in I15_INPUTS.items():
            read[name] = repr(Repository(fresh_vault(root / f"r-{name}", text)).read_config())
            after[name] = {}
            for path in WRITE_PATHS:
                vault = fresh_vault(root / f"w-{name}-{path}", text)
                write_back(vault, path)
                if (vault / "vault.yaml").read_text(encoding="utf-8") == text:
                    raise RuntimeError(("write-back changed nothing", name, path))
                after[name][path] = normalise(
                    (vault / "vault.yaml").read_text(encoding="utf-8")
                ).encode("utf-8")
        out["I15_READ_CONFIG"] = read
        out["I15_AFTER_WRITE"] = after
    return out


def main(target: str) -> None:
    import memfw

    values = capture()
    head = subprocess.run(
        ["git", "-C", str(Path(memfw.__file__).resolve().parents[2]), "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
    ).stdout.strip()
    lines = [
        '"""Round-9 golden values captured on v0.8.1 by ``capture_golden_r9.py``.',
        "",
        f"Captured on {head} with Python {sys.version.split()[0]}.  Do not edit by hand;",
        "regenerate only when the spec changes -- never to make a test pass.",
        '"""',
        "",
        "from __future__ import annotations",
        "",
        f"CAPTURED_ON = {head!r}",
        f"VAULT_ID_PLACEHOLDER = {VAULT_ID_PLACEHOLDER!r}",
        f"WRITE_PATHS = {WRITE_PATHS!r}",
        f"I15_INPUTS = {I15_INPUTS!r}",
    ]
    for key, value in values.items():
        lines.append(f"{key} = {value!r}")
    Path(target).write_text("\n".join(lines) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv[1])

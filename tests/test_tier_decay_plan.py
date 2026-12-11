"""``memfw tiers plan --json`` is a read-only preview of hot-tier cooling."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.errors import IntegrityError
from memfw.core.models import Layer, Tier
from memfw.core.repository import Repository
from tests._cli_output import plain_env, strip_ansi

NOW = datetime(2026, 6, 1, tzinfo=UTC)
NOW_ISO = "2026-06-01T00:00:00+00:00"
TITLE_MARKER = "SYNTH_TITLE_MARKER"
BODY_MARKER = "SYNTH_BODY_MARKER"

PREF_ID = "pref-100"
QUESTION_ID = "question-20"
PLAIN_ID = "plain-50"
ANCHOR_ID = "anchor-old"
FRESH_ID = "fresh-1"
COLD_ID = "cold-old"
HOT_NON_STUB = 5

ID_SET_KEYS = (
    "would_cool",
    "would_keep",
    "baseline_would_cool",
    "newly_cooled",
    "newly_kept",
    "exempt_anchor",
)
PLAN_KEYS = {
    "schema",
    "now",
    "table_source",
    "would_cool",
    "would_keep",
    "baseline_would_cool",
    "newly_cooled",
    "newly_kept",
    "by_bucket",
    "exempt_anchor",
}

# Body of a tier_decay document (not wrapped in a tier_decay key).
# preference stays hot at 100 idle days; open-question cools at 20.
SAMPLE_TABLE = """\
enabled: false
by_type:
  open-question:
    idle_days: 14
  preference:
    idle_days: 150
"""

VAULT_TABLE = """\
tier_decay:
  enabled: false
  by_type:
    preference:
      idle_days: 150
"""

_RUNNER = CliRunner()


def _clock(days_ago: int):
    when = NOW - timedelta(days=days_ago)
    return lambda: when


def _init(vault: Path) -> None:
    Repository(vault, clock=_clock(0)).init()


def _add(
    vault: Path,
    *,
    days_ago: int,
    memory_id: str,
    memory_type: str | None = None,
    layer: Layer = Layer.CURRENT,
    tier: Tier = Tier.HOT,
    open_question: dict[str, str] | None = None,
) -> None:
    Repository(vault, clock=_clock(days_ago)).add(
        TITLE_MARKER,
        BODY_MARKER,
        memory_id=memory_id,
        memory_type=memory_type,
        layer=layer,
        tier=tier,
        open_question=open_question,
        actor="human",
    )


def _populate(vault: Path) -> None:
    _init(vault)
    _add(vault, days_ago=100, memory_id=PREF_ID, memory_type="preference")
    _add(
        vault,
        days_ago=20,
        memory_id=QUESTION_ID,
        memory_type="open-question",
        open_question={"question": "synthetic?"},
    )
    _add(vault, days_ago=50, memory_id=PLAIN_ID)
    _add(vault, days_ago=100, memory_id=ANCHOR_ID, layer=Layer.ANCHOR)
    _add(vault, days_ago=1, memory_id=FRESH_ID)
    _add(vault, days_ago=100, memory_id=COLD_ID, memory_type="preference", tier=Tier.COLD)


def _install_vault_table(vault: Path) -> None:
    path = vault / "vault.yaml"
    text = path.read_text(encoding="utf-8")
    if not text.endswith("\n"):
        text += "\n"
    path.write_text(text + VAULT_TABLE, encoding="utf-8")


def _write_table(path: Path, text: str) -> Path:
    path.write_text(text, encoding="utf-8")
    return path


def _file_fingerprint(root: Path) -> dict[str, tuple[str, int, int]]:
    found: dict[str, tuple[str, int, int]] = {}
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        stat = path.stat()
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        found[path.relative_to(root).as_posix()] = (digest, stat.st_mode, stat.st_mtime_ns)
    return found


def _relative_dirs(root: Path) -> set[str]:
    return {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_dir()}


def _relative_files(root: Path) -> set[str]:
    return {path.relative_to(root).as_posix() for path in root.rglob("*") if path.is_file()}


def _invoke(
    vault: Path,
    home: Path,
    *,
    table: Path | None = None,
    idle_days: int | None = None,
):
    home.mkdir(exist_ok=True)
    args = ["--now", NOW_ISO, "tiers", "plan", "--json", "--root", str(vault)]
    if table is not None:
        args.extend(["--table", str(table)])
    if idle_days is not None:
        args.extend(["--idle-days", str(idle_days)])
    env = {
        "HOME": str(home),
        "XDG_CACHE_HOME": str(home),
        "XDG_CONFIG_HOME": str(home),
        "XDG_DATA_HOME": str(home),
    }
    files_before = _file_fingerprint(vault)
    dirs_before = _relative_dirs(vault)
    home_before = _relative_files(home)
    result = _RUNNER.invoke(app, args, env=env)
    assert _file_fingerprint(vault) == files_before
    assert _relative_dirs(vault) == dirs_before
    assert _relative_files(home) == home_before
    return result


def _leak_text(result) -> str:
    parts = [result.stdout, result.stderr, result.output]
    if result.exception is not None:
        parts.append(str(result.exception))
    return "\n".join(parts)


def _assert_no_leak(result, vault: Path) -> None:
    text = _leak_text(result)
    assert TITLE_MARKER not in text
    assert BODY_MARKER not in text
    assert str(vault) not in text


def _assert_id_set(block: object) -> dict:
    assert isinstance(block, dict)
    assert set(block) == {"count", "ids"}
    ids = block["ids"]
    assert isinstance(ids, list)
    assert type(block["count"]) is int
    assert block["count"] == len(ids)
    assert ids == sorted(ids)
    assert all(isinstance(item, str) for item in ids)
    return block


def _assert_plan_shape(payload: dict) -> None:
    assert set(payload) == PLAN_KEYS
    assert payload["schema"] == "memfw-tier-plan/1"
    assert payload["now"] == NOW.isoformat()
    assert payload["table_source"] in {"file", "vault", "none"}
    sets = {key: _assert_id_set(payload[key]) for key in ID_SET_KEYS}
    cooled = set(sets["would_cool"]["ids"])
    kept = set(sets["would_keep"]["ids"])
    anchors = set(sets["exempt_anchor"]["ids"])
    assert cooled.isdisjoint(kept)
    assert cooled.isdisjoint(anchors)
    assert kept.isdisjoint(anchors)
    assert len(cooled) + len(kept) + len(anchors) == HOT_NON_STUB
    assert COLD_ID not in cooled | kept | anchors
    assert ANCHOR_ID in anchors
    assert ANCHOR_ID not in cooled
    buckets = payload["by_bucket"]
    assert isinstance(buckets, list)
    assert buckets == sorted(buckets, key=lambda row: row["bucket"])
    for row in buckets:
        assert set(row) == {"bucket", "count", "would_cool"}
        assert isinstance(row["bucket"], str)
        assert type(row["count"]) is int
        assert type(row["would_cool"]) is int
    assert sum(row["count"] for row in buckets) == HOT_NON_STUB - len(anchors)
    assert sum(row["would_cool"] for row in buckets) == len(cooled)


def _payload(result, vault: Path) -> dict:
    assert result.exit_code == 0
    assert result.exception is None
    _assert_no_leak(result, vault)
    payload = json.loads(result.stdout)
    _assert_plan_shape(payload)
    return payload


def test_plan_without_table_matches_baseline(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _populate(vault)
    result = _invoke(vault, tmp_path / "home")
    payload = _payload(result, vault)

    assert payload["table_source"] == "none"
    assert payload["would_cool"]["ids"] == payload["baseline_would_cool"]["ids"]
    assert payload["newly_cooled"]["ids"] == []
    assert payload["newly_kept"]["ids"] == []
    assert PREF_ID in payload["would_cool"]["ids"]
    assert PLAIN_ID in payload["would_cool"]["ids"]
    assert QUESTION_ID not in payload["would_cool"]["ids"]
    assert FRESH_ID in payload["would_keep"]["ids"]
    assert payload["by_bucket"] == [{"bucket": "global", "count": 4, "would_cool": 2}]


def test_plan_table_file_applies_when_enabled_is_false(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _populate(vault)
    table = _write_table(tmp_path / "table.yaml", SAMPLE_TABLE)
    result = _invoke(vault, tmp_path / "home", table=table)
    payload = _payload(result, vault)

    assert payload["table_source"] == "file"
    assert PREF_ID not in payload["would_cool"]["ids"]
    assert PREF_ID in payload["newly_kept"]["ids"]
    assert PREF_ID in payload["baseline_would_cool"]["ids"]
    assert QUESTION_ID in payload["would_cool"]["ids"]
    assert QUESTION_ID in payload["newly_cooled"]["ids"]
    assert QUESTION_ID not in payload["baseline_would_cool"]["ids"]
    assert PLAIN_ID in payload["would_cool"]["ids"]
    assert payload["by_bucket"] == [
        {"bucket": "global", "count": 2, "would_cool": 1},
        {"bucket": "type:open-question", "count": 1, "would_cool": 1},
        {"bucket": "type:preference", "count": 1, "would_cool": 0},
    ]


def test_plan_vault_table_keeps_idle_preference(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _populate(vault)
    _install_vault_table(vault)
    result = _invoke(vault, tmp_path / "home")
    payload = _payload(result, vault)

    assert payload["table_source"] == "vault"
    assert PREF_ID in payload["newly_kept"]["ids"]
    assert PREF_ID in payload["baseline_would_cool"]["ids"]
    assert PREF_ID not in payload["would_cool"]["ids"]
    assert QUESTION_ID not in payload["would_cool"]["ids"]


def test_plan_idle_days_floor_with_sample_table(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _populate(vault)
    table = _write_table(tmp_path / "table.yaml", SAMPLE_TABLE)
    result = _invoke(vault, tmp_path / "home", table=table, idle_days=60)
    payload = _payload(result, vault)

    assert PREF_ID not in payload["would_cool"]["ids"]
    assert PLAIN_ID not in payload["would_cool"]["ids"]
    assert QUESTION_ID in payload["would_cool"]["ids"]
    assert FRESH_ID in payload["would_keep"]["ids"]


def test_plan_rejects_negative_idle_days_without_echoing_the_value(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _populate(vault)
    table = _write_table(
        tmp_path / "bad-table.yaml",
        "enabled: false\nby_type:\n  preference:\n    idle_days: -1\n",
    )
    result = _invoke(vault, tmp_path / "home", table=table)

    assert result.exit_code == 1
    assert result.stdout.strip() == ""
    text = "\n".join(
        part
        for part in (
            result.stderr,
            result.output,
            "" if result.exception is None else str(result.exception),
        )
        if part
    )
    assert "tier_decay.by_type.preference.idle_days" in text
    assert "-1" not in text
    assert TITLE_MARKER not in text
    assert BODY_MARKER not in text


def test_plan_table_enabled_must_be_bool(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _populate(vault)
    table = _write_table(
        tmp_path / "bad-enabled.yaml",
        'enabled: "off"\nby_type:\n  preference:\n    idle_days: 150\n',
    )
    result = _invoke(vault, tmp_path / "home", table=table)

    assert result.exit_code == 1
    assert result.stdout.strip() == ""
    text = "\n".join(
        part
        for part in (
            result.stderr,
            result.output,
            "" if result.exception is None else str(result.exception),
        )
        if part
    )
    assert "tier_decay.enabled" in text
    assert TITLE_MARKER not in text
    assert BODY_MARKER not in text


def _plan_process(vault: Path, table: Path) -> subprocess.CompletedProcess[str]:
    code = (
        "import sys\n"
        "from memfw.cli import app\n"
        "sys.argv = ['memfw', '--now', '2026-06-01T00:00:00+00:00', 'tiers', 'plan', "
        "'--json', '--root', sys.argv[1], '--table', sys.argv[2]]\n"
        "app()\n"
    )
    env = os.environ.copy()
    for key in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "NO_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    ):
        env.pop(key, None)
    completed = subprocess.run(
        [sys.executable, "-c", code, str(vault), str(table)],
        env=plain_env(env),
        capture_output=True,
        text=True,
        check=False,
    )
    # Stderr carries Typer's Rich error text; compare it without style codes
    # (GitHub Actions forces a terminal). Stdout stays raw.
    return subprocess.CompletedProcess(
        completed.args, completed.returncode, completed.stdout, strip_ansi(completed.stderr)
    )


def test_plan_unreadable_table_process_names_no_path(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _populate(vault)
    missing = tmp_path / "missing-table.yaml"
    bad_yaml = _write_table(tmp_path / "broken.yaml", "enabled: [\n")
    binary = tmp_path / "binary.yaml"
    binary.write_bytes(b"\xff\xfe not yaml")
    for path, expected in (
        (missing, "tier_decay table is missing or unreadable"),
        # r3 (0.8.1): parse and UTF-8 faults use the vault.yaml checks.
        (bad_yaml, "VaultYamlReadError: config_error"),
        (binary, "VaultYamlReadError: config_error"),
    ):
        result = _plan_process(vault, path)
        combined = result.stdout + result.stderr
        assert result.returncode == 1
        assert result.stdout.strip() == ""
        assert expected in result.stderr
        assert path.name not in combined
        assert str(path) not in combined
        assert str(vault) not in combined


def test_tiers_run_enabled_false_matches_absent_stdout(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _populate(vault)
    home = tmp_path / "home"
    home.mkdir()
    env = {
        "HOME": str(home),
        "XDG_CACHE_HOME": str(home),
        "XDG_CONFIG_HOME": str(home),
        "XDG_DATA_HOME": str(home),
    }
    args = [
        "--now",
        NOW_ISO,
        "--id-seed",
        "closed",
        "tiers",
        "run",
        "--dry-run",
        "--root",
        str(vault),
    ]
    absent = _RUNNER.invoke(app, args, env=env)
    _install_vault_table(vault)
    disabled = _RUNNER.invoke(app, args, env=env)

    assert absent.exit_code == 0
    assert disabled.exit_code == 0
    assert absent.stdout == disabled.stdout
    assert absent.exception is None and disabled.exception is None


def test_plan_cli_runner_does_not_chain_the_os_error(tmp_path: Path) -> None:
    vault = tmp_path / "vault"
    _populate(vault)
    missing = tmp_path / "missing-table.yaml"
    result = _invoke(vault, tmp_path / "home", table=missing)

    assert result.exit_code == 1
    assert isinstance(result.exception, IntegrityError)
    assert result.exception.__cause__ is None
    assert "missing-table" not in str(result.exception)

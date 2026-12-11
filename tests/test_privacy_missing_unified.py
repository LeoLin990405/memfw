"""Unified missing-privacy reading and the read-only privacy audit."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from memfw.cli import app
from memfw.core.privacy_audit import REMOTE_ENTRANCES, audit_report, impact_count
from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.okf.export import export_okf
from memfw.ports.privacy import (
    bind_unified,
    config_flag,
    current_unified,
    effective_level,
    missing_like,
    reset_unified,
    unified_read_level,
)
from memfw.projection import (
    FilterSettings,
    ProjectionPolicy,
    export_projection,
    filter_decision,
    resolve,
)
from memfw.projections.obsidian import ObsidianProjector
from memfw.recall.coordinator import Coordinator, InflightRegistry
from memfw.runtime.notes_gateway_loader import BoundedGatewayRunner

RUNNER = CliRunner()


def test_missing_like_covers_every_empty_form_and_not_real_strings() -> None:
    assert missing_like(None, present=False)
    assert missing_like(None, present=True)
    assert missing_like("")
    assert missing_like("   ")
    assert missing_like(1)
    assert missing_like(["public"])
    assert missing_like(True)
    assert not missing_like("none")
    assert not missing_like("null")
    assert not missing_like("public")
    assert not missing_like("secret")


def test_unified_flag_defaults_off_inside_the_helper() -> None:
    assert unified_read_level(None, present=False, unified=False) == effective_level(
        None, present=False
    )
    assert unified_read_level(None, present=False, unified=True) == "local-private"
    assert unified_read_level("secret", unified=True) == "unknown"
    assert unified_read_level("public", unified=True) == "public"
    assert unified_read_level("", legacy="public", unified=False) == effective_level(
        "", legacy="public"
    )


def test_malformed_values_stay_local_private_when_legacy_is_public() -> None:
    malformed = ["", "   ", 1, ["public"], True, {"a": 1}]
    for value in malformed:
        assert unified_read_level(value, legacy="public", unified=True) == "local-private"
        assert (
            unified_read_level(value, legacy="public", sensitivity="shared", unified=True)
            == "local-private"
        )
    assert unified_read_level(None, present=False, legacy="public", unified=True) == "public"
    assert unified_read_level(None, present=True, legacy="public", unified=True) == "public"
    assert unified_read_level("confidential", legacy="public", unified=True) == "unknown"
    assert unified_read_level("PUBLIC", legacy="public", unified=True) == "public"


def test_only_a_real_false_turns_a_switch_off() -> None:
    from memfw.ports.privacy import ConfigFlagError

    assert config_flag(None, "privacy", "missing_default_unified", default=True) is True
    assert config_flag({}, "privacy", "missing_default_unified", default=True) is True
    assert config_flag({"privacy": "no"}, "privacy", "missing_default_unified", default=True)
    with pytest.raises(ConfigFlagError, match="config_error"):
        config_flag(
            {"privacy": {"missing_default_unified": "false"}},
            "privacy",
            "missing_default_unified",
            default=True,
        )
    assert (
        config_flag(
            {"privacy": {"missing_default_unified": False}},
            "privacy",
            "missing_default_unified",
            default=True,
        )
        is False
    )


def _write(root: Path, name: str, front: str) -> None:
    directory = root / "memories"
    directory.mkdir(exist_ok=True)
    (directory / f"{name}.md").write_text(f"---\n{front}\n---\nbody of {name}\n", encoding="utf-8")


def test_audit_counts_missing_not_explicit_public(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "vault")
    repository.init()
    for name in ("a", "b", "c"):
        _write(repository.root, name, "title: synthetic")
    _write(repository.root, "p1", "title: synthetic\nprivacy: public")
    _write(repository.root, "p2", "title: synthetic\nprivacy: public")
    _write(
        repository.root,
        "tagged",
        "title: synthetic\ntags:\n  - privacy:local-private",
    )
    assert impact_count(repository.root, "local-private") == 3
    report = audit_report(repository.root, "local-private")
    assert set(report["entries"]) == set(REMOTE_ENTRANCES)
    assert set(report["entries"].values()) == {3}
    rendered = json.dumps(report)
    for secret in ("body of a", "synthetic", str(repository.root)):
        assert secret not in rendered
    before = repository.events_path.read_bytes()
    result = RUNNER.invoke(app, ["privacy", "audit", "--root", str(repository.root), "--json"])
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["entries"]["fleet_memory_search"] == 3
    assert repository.events_path.read_bytes() == before


def _blank_privacy(repository: Repository, memory_id: str, body: str) -> None:
    repository.add("Synthetic", body, memory_id=memory_id, privacy="public")
    path = repository.root / "memories" / f"{memory_id}.md"
    text = path.read_text(encoding="utf-8")
    assert "privacy: public" in text
    path.write_text(text.replace("privacy: public", 'privacy: ""', 1), encoding="utf-8")


def _tree_text(root: Path) -> str:
    parts: list[str] = []
    for path in sorted(root.rglob("*")):
        if path.is_file():
            parts.append(path.read_text(encoding="utf-8"))
    return "\n".join(parts)


def test_empty_privacy_stays_out_of_remote_export_and_obsidian(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_OBSIDIAN", raising=False)
    repository = Repository(tmp_path / "vault")
    repository.init()
    marker = "empty-privacy-export-marker-4419"
    _blank_privacy(repository, "blank1", marker)
    repository.add("Shown", "public export body", memory_id="pub1", privacy="public")

    bundle = tmp_path / "bundle"
    export_okf(repository.root, bundle, clearance="public,shared")
    exported = _tree_text(bundle)
    assert marker not in exported
    assert "public export body" in exported

    board = tmp_path / "board"
    ObsidianProjector(clearance="public,shared").build(repository.root, board)
    assert not (board / "memories" / "blank1.md").exists()
    assert (board / "memories" / "pub1.md").exists()
    assert marker not in _tree_text(board)

    config = repository.read_config()
    config["privacy"] = {"missing_default_unified": False}
    repository.configure(config)
    bundle_off = tmp_path / "bundle-off"
    export_okf(repository.root, bundle_off, clearance="public,shared")
    assert marker in _tree_text(bundle_off)
    board_off = tmp_path / "board-off"
    ObsidianProjector(clearance="public,shared").build(repository.root, board_off)
    assert (board_off / "memories" / "blank1.md").exists()


def test_audit_counts_malformed_values(tmp_path: Path) -> None:
    repository = Repository(tmp_path / "vault")
    repository.init()
    _write(repository.root, "empty", 'title: synthetic\nprivacy: ""')
    _write(repository.root, "blank", 'title: synthetic\nprivacy: "   "')
    _write(repository.root, "number", "title: synthetic\nprivacy: 1")
    _write(repository.root, "missing", "title: synthetic")
    _write(repository.root, "p1", "title: synthetic\nprivacy: public")
    _write(repository.root, "p2", "title: synthetic\nprivacy: public")
    assert impact_count(repository.root, "local-private") == 4


def test_recall_workers_see_the_bound_privacy_switch() -> None:
    runner = BoundedGatewayRunner()
    token = bind_unified(True)
    slot = None
    try:
        status, value = runner.run(current_unified, timeout_seconds=2)
        host = type("Host", (), {})()
        host.fanout_limit = 2
        host._registry = InflightRegistry()
        host.timer = lambda: 0.0
        slot = Coordinator._spawn(host, "provider:demo", 1, current_unified)
    finally:
        reset_unified(token)
    assert slot is not None
    assert slot.done.wait(2)
    assert (status, value) == ("ok", True)
    assert slot.error is None
    assert slot.value is True


def _stable_id(rel: str) -> str:
    return "f" + hashlib.sha256(rel.encode()).hexdigest()[:12]


def _rewrite_privacy(repository: Repository, memory_id: str, line: str | None) -> None:
    path = repository.root / "memories" / f"{memory_id}.md"
    text = path.read_text(encoding="utf-8")
    assert "privacy: public" in text
    if line is None:
        text = text.replace("privacy: public\n", "", 1)
    else:
        text = text.replace("privacy: public", line, 1)
    path.write_text(text, encoding="utf-8")


def test_legacy_public_hides_six_malformed_values(tmp_path: Path, monkeypatch, capsys) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for name in ("MEMFW_MCP_CLEARANCE", "MEMFW_CATALOG_DB", "MEMFW_CATALOG_ADMIT_OBSIDIAN"):
        monkeypatch.delenv(name, raising=False)
    repository = Repository(tmp_path / "vault")
    repository.init()
    config = repository.read_config()
    config["legacy_privacy_default"] = "public"
    repository.configure(config)

    forms: dict[str, str | None] = {
        "empty": 'privacy: ""',
        "blank": 'privacy: "   "',
        "number": "privacy: 1",
        "listing": "privacy: [a]",
        "flag": "privacy: true",
        "mapping": "privacy: {kind: note}",
        "absent": None,
        "null": "privacy: null",
        "shown": "privacy: public",
    }
    markers = {name: f"malformed-{name}-marker-4418" for name in forms}
    rels: dict[str, str] = {}
    for name, line in forms.items():
        rel = f"{name}-note.md"
        rels[name] = rel
        memory_id = _stable_id(rel)
        repository.add(
            f"Synthetic {name}",
            f"synthetic-privacy-batch {markers[name]}",
            memory_id=memory_id,
            tags=[f"fleet_path:{rel}"],
            privacy="public",
        )
        if line != "privacy: public":
            _rewrite_privacy(repository, memory_id, line)

    hidden = [markers[name] for name in ("empty", "blank", "number", "listing", "flag", "mapping")]
    visible = [markers[name] for name in ("absent", "null", "shown")]

    bundle = tmp_path / "bundle"
    export_okf(repository.root, bundle, clearance="public,shared")
    exported = _tree_text(bundle)
    for marker in hidden:
        assert marker not in exported
    for marker in visible:
        assert marker in exported

    board = tmp_path / "board"
    ObsidianProjector(clearance="public,shared").build(repository.root, board)
    board_text = _tree_text(board)
    for marker in hidden:
        assert marker not in board_text
    for marker in visible:
        assert marker in board_text

    meta = {
        "generated_at": "2026-12-05T00:00:00Z",
        "root": "/synthetic/files",
        "stats": {"items": len(forms)},
        "items": [
            {
                "path": rel,
                "lifecycle": "active",
                "privacy": "public",
                "scope": "fleet",
                "sensitivity": "fleet",
            }
            for rel in rels.values()
        ],
    }
    meta_path = tmp_path / "status" / "memory-meta-index.json"
    meta_path.parent.mkdir(parents=True)
    meta_path.write_text(json.dumps(meta), encoding="utf-8")
    projected = export_projection(
        repository.root,
        tmp_path / "projection",
        policy=ProjectionPolicy(skip_privacy=("local-private",)),
        lifecycle_source=meta_path,
        now=datetime(2026, 12, 5, tzinfo=UTC),
    )
    projected_text = _tree_text(Path(projected["tree"]))
    for marker in hidden:
        assert marker not in projected_text
    for marker in visible:
        assert marker in projected_text

    MemoryIndex(repository.index_path).rebuild(repository)
    gateway = Gateway(repository.root, fleet_compat=True)
    capsys.readouterr()
    gateway.handle(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {
                "name": "memory_search",
                "arguments": {"query": "synthetic-privacy-batch"},
            },
        }
    )
    payload = capsys.readouterr().out
    hidden_ids = [
        _stable_id(rels[name])
        for name in ("empty", "blank", "number", "listing", "flag", "mapping")
    ]
    visible_ids = [_stable_id(rels[name]) for name in ("absent", "null", "shown")]
    for memory_id in hidden_ids:
        assert memory_id not in payload
    for memory_id in visible_ids:
        assert memory_id in payload


def _meta_for(rels: list[str], path: Path) -> Path:
    payload = {
        "generated_at": "2026-12-05T00:00:00Z",
        "root": "/synthetic/files",
        "stats": {"items": len(rels)},
        "items": [
            {
                "path": rel,
                "lifecycle": "active",
                "privacy": "public",
                "scope": "fleet",
                "sensitivity": "fleet",
            }
            for rel in rels
        ],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_projection_keeps_catalogue_none_spelling(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_QMD", raising=False)
    repository = Repository(tmp_path / "vault")
    repository.init()
    rel = "catalogue-none.md"
    memory_id = _stable_id(rel)
    marker = "catalogue-none-marker-5525"
    repository.add(
        "Catalogue none",
        marker,
        memory_id=memory_id,
        tags=[f"fleet_path:{rel}"],
        privacy="public",
    )
    _rewrite_privacy(repository, memory_id, "privacy: none")
    meta = _meta_for([rel], tmp_path / "status" / "memory-meta-index.json")
    projected = export_projection(
        repository.root,
        tmp_path / "projection",
        policy=ProjectionPolicy(skip_privacy=("local-private",)),
        lifecycle_source=meta,
        now=datetime(2026, 12, 5, tzinfo=UTC),
        off_host=True,
    )
    assert marker in _tree_text(Path(projected["tree"]))


def test_skip_local_private_drops_a_field_tightened_to_unknown(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_QMD", raising=False)
    repository = Repository(tmp_path / "vault")
    repository.init()
    bad_rel, ok_rel = "tightened.md", "shown.md"
    bad_id, ok_id = _stable_id(bad_rel), _stable_id(ok_rel)
    bad_marker = "tightened-unknown-marker-5521"
    ok_marker = "tightened-public-marker-5522"
    repository.add(
        "Tightened",
        bad_marker,
        memory_id=bad_id,
        tags=[f"fleet_path:{bad_rel}", "privacy:secret"],
        privacy="public",
    )
    repository.add(
        "Shown",
        ok_marker,
        memory_id=ok_id,
        tags=[f"fleet_path:{ok_rel}"],
        privacy="public",
    )
    _rewrite_privacy(repository, bad_id, 'privacy: ""')
    meta = _meta_for([bad_rel, ok_rel], tmp_path / "status" / "memory-meta-index.json")
    projected = export_projection(
        repository.root,
        tmp_path / "projection",
        policy=ProjectionPolicy(skip_privacy=("local-private",)),
        lifecycle_source=meta,
        now=datetime(2026, 12, 5, tzinfo=UTC),
    )
    text = _tree_text(Path(projected["tree"]))
    assert bad_marker not in text
    assert ok_marker in text


def test_fast_path_does_not_reuse_a_switch_off_generation(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_QMD", raising=False)
    repository = Repository(tmp_path / "vault")
    repository.init()
    config = repository.read_config()
    config["privacy"] = {"missing_default_unified": False}
    repository.configure(config)
    empty_rel, ok_rel = "empty.md", "shown.md"
    empty_id, ok_id = _stable_id(empty_rel), _stable_id(ok_rel)
    empty_marker = "switch-off-empty-marker-5523"
    ok_marker = "switch-off-public-marker-5524"
    for rel, memory_id, marker in (
        (empty_rel, empty_id, empty_marker),
        (ok_rel, ok_id, ok_marker),
    ):
        repository.add(
            "Synthetic",
            marker,
            memory_id=memory_id,
            tags=[f"fleet_path:{rel}"],
            privacy="public",
        )
    _rewrite_privacy(repository, empty_id, 'privacy: ""')
    meta = _meta_for([empty_rel, ok_rel], tmp_path / "status" / "memory-meta-index.json")
    policy = ProjectionPolicy(skip_privacy=("local-private",))
    moment = datetime(2026, 12, 5, tzinfo=UTC)
    first = export_projection(
        repository.root,
        tmp_path / "off",
        policy=policy,
        lifecycle_source=meta,
        now=moment,
    )
    assert empty_marker in _tree_text(Path(first["tree"]))
    config = repository.read_config()
    config["privacy"] = {"missing_default_unified": True}
    repository.configure(config)
    second = export_projection(
        repository.root,
        tmp_path / "on",
        policy=policy,
        lifecycle_source=meta,
        previous=Path(first["manifest_path"]),
        now=moment,
    )
    assert second["status"] == "exported"
    assert empty_marker not in _tree_text(Path(second["tree"]))
    assert ok_marker in _tree_text(Path(second["tree"]))
    third = export_projection(
        repository.root,
        tmp_path / "again",
        policy=policy,
        lifecycle_source=meta,
        previous=Path(second["manifest_path"]),
        now=moment,
    )
    assert third["status"] == "no_change_fast_path"


def test_catalog_resolve_filter_matches_export_for_an_absent_key(
    tmp_path: Path, monkeypatch
) -> None:
    """QMD admission still calls a missing key public. The outlet must not.

    Export with ``--skip-privacy local-private,unknown`` withholds the body.
    ``filter_decision`` on the resolve payload must withhold it for the same
    clearance and keep it when ``local-private`` is allowed. An explicit
    public memory stays in both.
    """

    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    repository = Repository(tmp_path / "vault")
    repository.init()
    absent_rel, shown_rel = "absent-shared.md", "shown-public.md"
    absent_id, shown_id = _stable_id(absent_rel), _stable_id(shown_rel)
    repository.add(
        "Absent shared tag",
        "absent-shared-marker-6610",
        memory_id=absent_id,
        tags=[f"fleet_path:{absent_rel}", "SENSITIVITY:shared"],
        privacy="public",
    )
    repository.add(
        "Shown public",
        "shown-public-marker-6611",
        memory_id=shown_id,
        tags=[f"fleet_path:{shown_rel}"],
        privacy="public",
    )
    _rewrite_privacy(repository, absent_id, None)
    meta = tmp_path / "status" / "memory-meta-index.json"
    meta.parent.mkdir(parents=True, exist_ok=True)
    meta.write_text(
        json.dumps(
            {
                "generated_at": "2026-12-05T00:00:00Z",
                "root": "/synthetic/files",
                "stats": {"items": 2},
                "items": [
                    {
                        "path": absent_rel,
                        "lifecycle": "active",
                        "privacy": None,
                        "scope": "fleet",
                    },
                    {
                        "path": shown_rel,
                        "lifecycle": "active",
                        "privacy": "public",
                        "scope": "fleet",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    moment = datetime(2026, 12, 5, tzinfo=UTC)
    projected = export_projection(
        repository.root,
        tmp_path / "projection",
        policy=ProjectionPolicy(skip_privacy=("local-private", "unknown")),
        lifecycle_source=meta,
        now=moment,
    )
    manifest = json.loads(Path(projected["manifest_path"]).read_text(encoding="utf-8"))
    exported = {item["id"] for item in manifest["documents"]}
    assert absent_id not in exported
    assert shown_id in exported
    payload = resolve(repository.root, [absent_id, shown_id], lifecycle_source=meta)
    by_id = {item["id"]: item for item in payload["documents"]}
    remote = FilterSettings(clearance=frozenset({"public", "shared"}), now=moment)
    local = FilterSettings(clearance=frozenset({"public", "shared", "local-private"}), now=moment)
    assert filter_decision(by_id[absent_id], remote)[0] == "filtered_privacy"
    assert filter_decision(by_id[shown_id], remote)[0] is None
    assert filter_decision(by_id[absent_id], local)[0] is None
    assert by_id[absent_id]["admission_unified_level"] == "local-private"


def test_wide_none_clearance_keeps_a_legacy_visible_missing_key(
    tmp_path: Path, monkeypatch
) -> None:
    """``{none, local-private}`` allows every storable level.

    Catalog admission expands ``none`` to ``public`` and ``shared``. A missing
    key or YAML null whose vault default is one of those levels is written by
    export and must stay in ``filter_decision``. ``{none}`` alone and
    ``{public, shared}`` keep that same body. Off-host still drops a stamped
    ``local-private``.
    """

    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    moment = datetime(2026, 12, 5, tzinfo=UTC)
    wide = FilterSettings(clearance=frozenset({"none", "local-private"}), now=moment)
    only_none = FilterSettings(clearance=frozenset({"none"}), now=moment)
    remote = FilterSettings(clearance=frozenset({"public", "shared"}), now=moment)

    for legacy in ("public", "shared"):
        root = tmp_path / legacy
        repository = Repository(root / "vault")
        repository.init()
        config = repository.read_config()
        config["legacy_privacy_default"] = legacy
        repository.configure(config)
        forms = {
            "absent": None,
            "null": "privacy: null",
            "shown": "privacy: public",
            "spelling": "privacy: none",
        }
        ids = {name: _stable_id(f"{legacy}-{name}.md") for name in forms}
        for name, line in forms.items():
            repository.add(
                f"{legacy} {name}",
                f"wide-clearance-{legacy}-{name}-marker",
                memory_id=ids[name],
                tags=[f"fleet_path:{legacy}-{name}.md"],
                privacy="public",
            )
            if line != "privacy: public":
                _rewrite_privacy(repository, ids[name], line)
        meta = root / "status" / "memory-meta-index.json"
        meta.parent.mkdir(parents=True, exist_ok=True)
        meta.write_text(
            json.dumps(
                {
                    "generated_at": "2026-12-05T00:00:00Z",
                    "root": "/synthetic/files",
                    "stats": {"items": len(forms)},
                    "items": [
                        {
                            "path": f"{legacy}-{name}.md",
                            "lifecycle": "active",
                            "privacy": "public" if name in {"shown", "spelling"} else None,
                            "scope": "fleet",
                        }
                        for name in forms
                    ],
                }
            ),
            encoding="utf-8",
        )
        projected = export_projection(
            repository.root,
            root / "projection",
            policy=ProjectionPolicy(skip_privacy=("local-private", "unknown")),
            lifecycle_source=meta,
            now=moment,
            off_host=True,
        )
        manifest = json.loads(Path(projected["manifest_path"]).read_text(encoding="utf-8"))
        exported = {item["id"] for item in manifest["documents"]}
        assert exported == set(ids.values()), legacy
        payload = resolve(repository.root, list(ids.values()), lifecycle_source=meta)
        by_id = {item["id"]: item for item in payload["documents"]}
        for name in forms:
            record = by_id[ids[name]]
            assert filter_decision(record, wide)[0] is None, (legacy, name)
            assert filter_decision(record, wide, off_host=True)[0] is None, (legacy, name)
            assert filter_decision(record, only_none)[0] is None, (legacy, name)
            assert filter_decision(record, remote)[0] is None, (legacy, name)
        for name in ("absent", "null"):
            assert by_id[ids[name]]["admission_unified_level"] == legacy
        for name in ("shown", "spelling"):
            assert "admission_unified_level" not in by_id[ids[name]]

    repository = Repository(tmp_path / "default" / "vault")
    repository.init()
    absent_id = _stable_id("default-absent.md")
    repository.add(
        "Default absent",
        "wide-clearance-default-absent-marker",
        memory_id=absent_id,
        tags=["fleet_path:default-absent.md"],
        privacy="public",
    )
    _rewrite_privacy(repository, absent_id, None)
    meta = tmp_path / "default" / "status" / "memory-meta-index.json"
    meta.parent.mkdir(parents=True, exist_ok=True)
    meta.write_text(
        json.dumps(
            {
                "generated_at": "2026-12-05T00:00:00Z",
                "root": "/synthetic/files",
                "stats": {"items": 1},
                "items": [
                    {
                        "path": "default-absent.md",
                        "lifecycle": "active",
                        "privacy": None,
                        "scope": "fleet",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    payload = resolve(repository.root, [absent_id], lifecycle_source=meta)
    record = payload["documents"][0]
    assert record["admission_unified_level"] == "local-private"
    assert filter_decision(record, wide)[0] is None
    assert filter_decision(record, wide, off_host=True)[0] == "filtered_privacy"
    assert filter_decision(record, only_none, off_host=True)[0] is None

"""Slice A round 6: one projection snapshot for privacy, fast path, and failures."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

import memfw.projection as projection
from memfw.core.repository import Repository
from memfw.core.vault_yaml import MAX_VAULT_YAML_BYTES, VaultYamlSnapshot

NOW = datetime(2026, 12, 7, tzinfo=UTC)
PUBLIC_BODY = "r6-public-body"
SHARED_BODY = "r6-shared-body"
NONE_BODY = "r6-none-body"
LOCAL_BODY = "r6-local-private-body"
HIDDEN = {
    "empty": "r6-empty-body",
    "blank": "r6-blank-body",
    "number": "r6-number-body",
    "missing": "r6-missing-body",
    "confidential": "r6-confidential-body",
}
LEAK_ID = "zzleakmarker991"


def _configure(repository: Repository, *, unified: bool, legacy: str) -> None:
    config = repository.read_config()
    config["legacy_privacy_default"] = legacy
    config["privacy"] = {"missing_default_unified": unified}
    repository.configure(config)


def _meta(rels: list[str], path: Path) -> Path:
    payload = {
        "generated_at": "2026-12-07T00:00:00Z",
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


def _add(repository: Repository, rel: str, body: str, privacy: str = "public") -> str:
    memory_id = projection.stable_id(rel)
    repository.add(
        "Synthetic",
        body,
        memory_id=memory_id,
        tags=[f"fleet_path:{rel}"],
        privacy=privacy,
    )
    return memory_id


def _rewrite(repository: Repository, memory_id: str, line: str | None) -> None:
    path = repository.root / "memories" / f"{memory_id}.md"
    text = path.read_text(encoding="utf-8")
    if line is None:
        text = text.replace("privacy: public\n", "", 1)
    else:
        text = text.replace("privacy: public", line, 1)
    path.write_text(text, encoding="utf-8")


def _prepare(monkeypatch: pytest.MonkeyPatch, qmd: str | None = "0") -> None:
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    if qmd is None:
        monkeypatch.delenv("MEMFW_CATALOG_ADMIT_QMD", raising=False)
    else:
        monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", qmd)


def _vault(tmp_path: Path, name: str = "vault") -> Repository:
    repository = Repository(tmp_path / name)
    repository.init()
    return repository


def _export(repository: Repository, meta: Path, out: Path, **kwargs: object) -> dict[str, object]:
    return projection.export_projection(
        repository.root,
        out,
        lifecycle_source=meta,
        now=NOW,
        **kwargs,  # type: ignore[arg-type]
    )


def _tree_text(tree: Path) -> str:
    parts: list[str] = []
    for path in sorted(tree.rglob("*")):
        if path.is_file():
            parts.append(path.read_text(encoding="utf-8"))
    return "\n".join(parts)


def _rendered(result: dict[str, object]) -> dict[str, bytes]:
    folder = Path(str(result["tree"])) / "files" / "memories"
    files = sorted(path for path in folder.iterdir() if path.is_file())
    return {path.name: path.read_bytes() for path in files}


def _manifest(result: dict[str, object]) -> dict[str, object]:
    return json.loads(Path(str(result["manifest_path"])).read_text(encoding="utf-8"))


def _quiet_qmd(monkeypatch: pytest.MonkeyPatch) -> None:
    _prepare(monkeypatch, "0")


@pytest.mark.parametrize("qmd", ["0", "1"])
def test_default_export_withholds_missing_and_malformed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, qmd: str
) -> None:
    _prepare(monkeypatch, qmd)
    repository = _vault(tmp_path)
    _configure(repository, unified=True, legacy="public")
    forms = {
        "empty": 'privacy: ""',
        "blank": 'privacy: "   "',
        "number": "privacy: 1",
        "missing": None,
        "confidential": "privacy: confidential",
        "none": "privacy: none",
    }
    rels = [f"{name}.md" for name in (*forms, "public", "shared", "local")]
    _add(repository, "public.md", PUBLIC_BODY, "public")
    _add(repository, "shared.md", SHARED_BODY, "shared")
    _add(repository, "local.md", LOCAL_BODY, "local-private")
    for name, line in forms.items():
        memory_id = _add(repository, f"{name}.md", HIDDEN.get(name, NONE_BODY))
        if line != "privacy: public":
            _rewrite(repository, memory_id, line)
    meta = _meta(rels, tmp_path / "status" / "memory-meta-index.json")
    result = _export(repository, meta, tmp_path / "out")
    text = _tree_text(Path(str(result["tree"])))
    assert HIDDEN["confidential"] not in text
    assert PUBLIC_BODY in text
    assert SHARED_BODY in text
    assert NONE_BODY in text
    if qmd == "0":
        # Missing and malformed match explicit local-private: both are written.
        assert LOCAL_BODY in text
        for name in ("empty", "blank", "number", "missing"):
            assert HIDDEN[name] in text
    else:
        for marker in HIDDEN.values():
            assert marker not in text
    config = _manifest(result)["config"]
    assert isinstance(config, dict)
    assert config["privacy_unified"] is True
    assert config["legacy_privacy_default"] == "public"
    assert config["skip_privacy"] == []
    assert "off_host" not in config


def test_export_follows_the_first_memory_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _quiet_qmd(monkeypatch)
    repository = _vault(tmp_path)
    _configure(repository, unified=True, legacy="public")
    rel = "first-read.md"
    memory_id = _add(repository, rel, "r6-first-read-body")
    meta = _meta([rel], tmp_path / "status" / "memory-meta-index.json")
    target = repository.root / "memories" / f"{memory_id}.md"
    original = target.read_bytes()
    poisoned = original.replace(b"r6-first-read-body", b"r6-second-read-body").replace(
        b"privacy: public", b'privacy: ""'
    )
    seen = {"bytes": 0, "text": 0}
    real_bytes = Path.read_bytes
    real_text = Path.read_text

    def read_bytes(self: Path) -> bytes:
        data = real_bytes(self)
        if self.name == target.name and self.parent == target.parent:
            seen["bytes"] += 1
            if seen["bytes"] > 1:
                return poisoned
        return data

    def read_text(self: Path, *args: object, **kwargs: object) -> str:
        if self.name == target.name and self.parent == target.parent:
            seen["text"] += 1
            return poisoned.decode()
        return real_text(self, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "read_bytes", read_bytes)
    monkeypatch.setattr(Path, "read_text", read_text)
    result = _export(repository, meta, tmp_path / "out")
    text = _tree_text(Path(str(result["tree"])))
    assert "r6-first-read-body" in text
    assert "r6-second-read-body" not in text


def _switch_pair(tmp_path: Path, name: str) -> tuple[Repository, Path]:
    repository = _vault(tmp_path, name)
    missing = _add(repository, "missing.md", HIDDEN["missing"])
    _rewrite(repository, missing, None)
    _add(repository, "public.md", PUBLIC_BODY)
    meta = _meta(
        ["missing.md", "public.md"],
        tmp_path / name / "status" / "memory-meta-index.json",
    )
    return repository, meta


def test_incremental_on_to_off_matches_cold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _quiet_qmd(monkeypatch)
    repository, meta = _switch_pair(tmp_path, "on-off")
    _configure(repository, unified=True, legacy="public")
    opened = _export(repository, meta, tmp_path / "on")
    assert HIDDEN["missing"] in _tree_text(Path(str(opened["tree"])))
    _configure(repository, unified=False, legacy="public")
    incremental = _export(
        repository,
        meta,
        tmp_path / "inc",
        previous=Path(str(opened["manifest_path"])),
    )
    cold = _export(repository, meta, tmp_path / "cold")
    assert incremental["status"] == "exported"
    assert cold["status"] == "exported"
    assert _rendered(incremental) == _rendered(cold)
    assert HIDDEN["missing"] in _tree_text(Path(str(cold["tree"])))
    assert _manifest(incremental)["config"] == _manifest(cold)["config"]


def test_incremental_off_to_on_matches_cold(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _quiet_qmd(monkeypatch)
    repository, meta = _switch_pair(tmp_path, "off-on")
    _configure(repository, unified=False, legacy="public")
    opened = _export(repository, meta, tmp_path / "off")
    assert HIDDEN["missing"] in _tree_text(Path(str(opened["tree"])))
    _configure(repository, unified=True, legacy="public")
    incremental = _export(
        repository,
        meta,
        tmp_path / "inc",
        previous=Path(str(opened["manifest_path"])),
    )
    cold = _export(repository, meta, tmp_path / "cold")
    assert incremental["status"] == "exported"
    assert _rendered(incremental) == _rendered(cold)
    assert HIDDEN["missing"] in _tree_text(Path(str(cold["tree"])))
    assert PUBLIC_BODY in _tree_text(Path(str(cold["tree"])))
    config = _manifest(cold)["config"]
    assert isinstance(config, dict)
    assert config["privacy_unified"] is True
    assert config["legacy_privacy_default"] == "public"


def test_previous_manifest_without_privacy_keys_is_not_a_fast_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _quiet_qmd(monkeypatch)
    repository, meta = _switch_pair(tmp_path, "stripped")
    _configure(repository, unified=True, legacy="public")
    first = _export(repository, meta, tmp_path / "first")
    payload = _manifest(first)
    config = payload["config"]
    assert isinstance(config, dict)
    config.pop("privacy_unified")
    config.pop("legacy_privacy_default")
    previous = tmp_path / "prev" / "manifest.json"
    previous.parent.mkdir()
    previous.write_text(json.dumps(payload), encoding="utf-8")
    incremental = _export(repository, meta, tmp_path / "inc", previous=previous)
    cold = _export(repository, meta, tmp_path / "cold")
    assert incremental["status"] == "exported"
    assert _rendered(incremental) == _rendered(cold)
    rewritten = _manifest(incremental)["config"]
    assert isinstance(rewritten, dict)
    assert rewritten["privacy_unified"] is True
    assert rewritten["legacy_privacy_default"] == "public"


def test_matching_privacy_config_still_fast_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _quiet_qmd(monkeypatch)
    repository, meta = _switch_pair(tmp_path, "same")
    _configure(repository, unified=True, legacy="public")
    first = _export(repository, meta, tmp_path / "first")
    second = _export(
        repository,
        meta,
        tmp_path / "second",
        previous=Path(str(first["manifest_path"])),
    )
    assert second["status"] == "no_change_fast_path"


def _bad_pair(tmp_path: Path, name: str) -> tuple[Repository, Path]:
    repository = _vault(tmp_path, name)
    _configure(repository, unified=False, legacy="public")
    empty = _add(repository, "empty.md", HIDDEN["empty"])
    _rewrite(repository, empty, 'privacy: ""')
    missing = _add(repository, "missing.md", HIDDEN["missing"])
    _rewrite(repository, missing, None)
    _add(repository, "public.md", PUBLIC_BODY)
    meta = _meta(
        ["empty.md", "missing.md", "public.md"],
        tmp_path / name / "meta" / "memory-meta-index.json",
    )
    return repository, meta


def _assert_fail_closed(result: dict[str, object]) -> None:
    text = _tree_text(Path(str(result["tree"])))
    # Unreadable config is switch-on and legacy local-private. On QMD=0 a
    # missing or malformed row is written, the same as explicit local-private.
    assert HIDDEN["empty"] in text
    assert HIDDEN["missing"] in text
    assert PUBLIC_BODY in text
    config = _manifest(result)["config"]
    assert isinstance(config, dict)
    assert config["privacy_unified"] is True
    assert config["legacy_privacy_default"] == "local-private"


def test_duplicate_vault_yaml_keys_fail_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _quiet_qmd(monkeypatch)
    repository, meta = _bad_pair(tmp_path, "dup")
    (repository.root / "vault.yaml").write_text(
        "schema_version: 1\n"
        "legacy_privacy_default: public\n"
        "privacy:\n"
        "  missing_default_unified: false\n"
        "privacy:\n"
        "  missing_default_unified: false\n",
        encoding="utf-8",
    )
    _assert_fail_closed(_export(repository, meta, tmp_path / "out"))


def test_symlink_vault_yaml_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _quiet_qmd(monkeypatch)
    repository, meta = _bad_pair(tmp_path, "link")
    target = repository.root / "vault.yaml.real"
    target.write_text(
        "schema_version: 1\n"
        "legacy_privacy_default: public\n"
        "privacy:\n"
        "  missing_default_unified: false\n",
        encoding="utf-8",
    )
    link = repository.root / "vault.yaml"
    link.unlink()
    link.symlink_to(target.name)
    _assert_fail_closed(_export(repository, meta, tmp_path / "out"))


def test_oversize_vault_yaml_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _quiet_qmd(monkeypatch)
    repository, meta = _bad_pair(tmp_path, "huge")
    prefix = (
        b"schema_version: 1\n"
        b"legacy_privacy_default: public\n"
        b"privacy:\n"
        b"  missing_default_unified: false\n"
        b"#"
    )
    pad = b"x" * (MAX_VAULT_YAML_BYTES + 1 - len(prefix))
    (repository.root / "vault.yaml").write_bytes(prefix + pad)
    _assert_fail_closed(_export(repository, meta, tmp_path / "out"))


def test_second_vault_yaml_read_cannot_change_the_filter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _quiet_qmd(monkeypatch)
    repository, meta = _switch_pair(tmp_path, "once")
    _configure(repository, unified=True, legacy="public")
    calls = {"n": 0}
    real = projection.read_vault_yaml

    def wrapped(root: Path) -> VaultYamlSnapshot:
        calls["n"] += 1
        if calls["n"] == 1:
            return real(root)
        return VaultYamlSnapshot(
            config={
                "legacy_privacy_default": "public",
                "privacy": {"missing_default_unified": False},
            }
        )

    monkeypatch.setattr(projection, "read_vault_yaml", wrapped)
    result = _export(repository, meta, tmp_path / "out")
    assert calls["n"] == 1
    text = _tree_text(Path(str(result["tree"])))
    assert HIDDEN["missing"] in text
    assert PUBLIC_BODY in text
    config = _manifest(result)["config"]
    assert isinstance(config, dict)
    assert config["privacy_unified"] is True
    assert config["legacy_privacy_default"] == "public"


def _plant_invalid(repository: Repository) -> None:
    (repository.root / "memories" / f"{LEAK_ID}.md").write_text(
        "not frontmatter\n",
        encoding="utf-8",
    )


def _blob(result: dict[str, object]) -> str:
    return _tree_text(Path(str(result["tree"])))


def test_filtering_failures_omit_item_identifiers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _quiet_qmd(monkeypatch)
    repository = _vault(tmp_path, "filter")
    _configure(repository, unified=True, legacy="public")
    _add(repository, "public.md", PUBLIC_BODY)
    _plant_invalid(repository)
    meta = _meta(["public.md"], tmp_path / "filter-meta" / "memory-meta-index.json")
    result = _export(repository, meta, tmp_path / "out")
    assert LEAK_ID not in _blob(result)
    lines = Path(str(result["failures_path"])).read_text(encoding="utf-8").splitlines()
    parsed = [json.loads(line) for line in lines]
    assert parsed
    assert all(set(item) == {"count", "reason"} for item in parsed)
    assert any(item["reason"] == "invalid" and item["count"] >= 1 for item in parsed)


def test_switch_off_failures_keep_per_item_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _quiet_qmd(monkeypatch)
    repository = _vault(tmp_path, "baseline")
    _configure(repository, unified=False, legacy="public")
    _add(repository, "public.md", PUBLIC_BODY)
    _plant_invalid(repository)
    meta = _meta(["public.md"], tmp_path / "base-meta" / "memory-meta-index.json")
    result = _export(repository, meta, tmp_path / "out")
    rows = [
        json.loads(line)
        for line in Path(str(result["failures_path"])).read_text(encoding="utf-8").splitlines()
    ]
    matched = [row for row in rows if row.get("id") == LEAK_ID]
    assert matched
    assert matched[0]["reason"] == "invalid"
    assert "detail" in matched[0]


@pytest.mark.parametrize(
    "kwargs",
    [
        {"off_host": True},
        {"policy": projection.ProjectionPolicy(skip_privacy=("local-private",))},
    ],
)
def test_skip_and_off_host_failures_are_counts_when_switch_is_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, kwargs: dict[str, object]
) -> None:
    _quiet_qmd(monkeypatch)
    repository = _vault(tmp_path, "modes")
    _configure(repository, unified=False, legacy="public")
    _add(repository, "public.md", PUBLIC_BODY)
    _plant_invalid(repository)
    meta = _meta(["public.md"], tmp_path / "mode-meta" / "memory-meta-index.json")
    result = _export(repository, meta, tmp_path / "out", **kwargs)
    assert LEAK_ID not in _blob(result)
    rows = [
        json.loads(line)
        for line in Path(str(result["failures_path"])).read_text(encoding="utf-8").splitlines()
    ]
    assert rows
    assert all(set(row) == {"count", "reason"} for row in rows)

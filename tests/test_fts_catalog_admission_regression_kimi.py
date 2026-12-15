"""End-to-end regressions for opt-in FTS catalog admission; synthetic data only."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Any

import memfw_catalog_contract
import pytest
import yaml

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.index.readonly import search_vault
from memfw.ontology.model import Concept, save_concept


def _repository(tmp_path: Path, *, legacy_privacy: str = "public") -> Repository:
    repository = Repository(tmp_path / "vault")
    repository.init()
    config_path = repository.root / "vault.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["legacy_privacy_default"] = legacy_privacy
    config_path.write_text(yaml.safe_dump(config, sort_keys=False), encoding="utf-8")
    return repository


def _write_memory(
    repository: Repository,
    memory_id: str,
    body: str,
    *,
    privacy: str | None = "public",
    tags: tuple[str, ...] = (),
    related: tuple[str, ...] = (),
    about: tuple[str, ...] = (),
) -> None:
    lines = [
        "---",
        f"id: {memory_id}",
        f"title: {memory_id}",
        "tenant: tenant-a",
        "source: manual",
        "status: confirmed",
        "created_at: 2026-01-01T00:00:00Z",
        "updated_at: 2026-01-01T00:00:00Z",
    ]
    if privacy is not None:
        lines.append(f"privacy: {privacy}")
    lines.extend(
        [
            f"tags: {list(tags)!r}",
            f"related: {list(related)!r}",
            f"about: {list(about)!r}",
            "---",
            "",
            body,
        ]
    )
    (repository.root / "memories" / f"{memory_id}.md").write_text(
        "\n".join(lines), encoding="utf-8"
    )


def _add_alias_concept(repository: Repository) -> None:
    save_concept(
        repository.root,
        Concept("concept:alias", "Concept", "aliasneedle", status="active"),
        apply=True,
    )


def _alias_vault(tmp_path: Path) -> Repository:
    repository = _repository(tmp_path)
    _write_memory(repository, "lexical", "lexicalneedle body")
    _write_memory(
        repository,
        "alias",
        "unrelated body",
        about=("concept:alias",),
    )
    MemoryIndex(repository.index_path).rebuild(repository)
    _add_alias_concept(repository)
    return repository


def _ids(payload: dict[str, Any]) -> list[str]:
    return [str(item["id"]) for item in payload["results"]]


def test_lexical_and_alias_primary_hits_use_unified_admit(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repository = _alias_vault(tmp_path)
    real_admit = memfw_catalog_contract.admit
    admitted: list[str] = []

    def probe(obj: Any, profile: Any) -> Any:
        admitted.append(str(obj.ref))
        return real_admit(obj, profile)

    monkeypatch.setattr(memfw_catalog_contract, "admit", probe)
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_FTS", raising=False)
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    assert _ids(search_vault(repository.root, "lexicalneedle", tenant="tenant-a")) == [
        "lexical"
    ]
    assert _ids(search_vault(repository.root, "aliasneedle", tenant="tenant-a")) == ["alias"]
    assert admitted == []

    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1")
    assert _ids(search_vault(repository.root, "lexicalneedle", tenant="tenant-a")) == [
        "lexical"
    ]
    assert _ids(search_vault(repository.root, "aliasneedle", tenant="tenant-a")) == ["alias"]
    assert admitted == ["mem:lexical", "mem:alias"]


def test_active_tombstones_reject_primary_hits_before_other_rules(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repository = _alias_vault(tmp_path)
    for memory_id in ("lexical", "alias"):
        path = repository.root / "memories" / f"{memory_id}.md"
        path.write_text(
            path.read_text(encoding="utf-8").replace("privacy: public", 'privacy: ""'),
            encoding="utf-8",
        )
    database = tmp_path / "catalog.sqlite3"
    with sqlite3.connect(database) as connection:
        connection.execute(
            "CREATE TABLE tombstones (ref TEXT, reason TEXT, time TEXT, PRIMARY KEY(ref, time))"
        )
        connection.executemany(
            "INSERT INTO tombstones(ref, reason, time) VALUES (?, ?, ?)",
            [
                ("mem:lexical", "deleted", "2026-01-02T00:00:00Z"),
                ("mem:alias", "forgotten", "2026-01-02T00:00:00Z"),
            ],
        )

    real_admit = memfw_catalog_contract.admit
    reasons: list[tuple[str, str | None]] = []

    def probe(obj: Any, profile: Any) -> Any:
        verdict = real_admit(obj, profile)
        reasons.append((str(obj.ref), verdict.reason))
        return verdict

    monkeypatch.setattr(memfw_catalog_contract, "admit", probe)
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1")
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    for query in ("lexicalneedle", "aliasneedle"):
        assert search_vault(repository.root, query, tenant="tenant-a")["results"] == []
    assert reasons == [("mem:lexical", "tombstone"), ("mem:alias", "tombstone")]

    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_FTS")
    assert _ids(search_vault(repository.root, "lexicalneedle", tenant="tenant-a")) == [
        "lexical"
    ]
    assert _ids(search_vault(repository.root, "aliasneedle", tenant="tenant-a")) == ["alias"]


def test_configured_catalog_read_failure_fails_closed_only_when_enabled(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    repository = _repository(tmp_path)
    _write_memory(repository, "lexical", "lexicalneedle body")
    MemoryIndex(repository.index_path).rebuild(repository)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(tmp_path / "missing.sqlite3"))
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1")

    blocked = search_vault(repository.root, "lexicalneedle", tenant="tenant-a")
    assert blocked["results"] == []
    assert blocked["degraded"] is True
    assert blocked["errors"] == ["catalog_admission_unavailable"]

    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_FTS")
    assert _ids(search_vault(repository.root, "lexicalneedle", tenant="tenant-a")) == [
        "lexical"
    ]


@pytest.mark.parametrize("clearance", [None, "public"])
def test_related_missing_and_unreadable_files_fail_closed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, clearance: str | None
) -> None:
    repository = _repository(tmp_path)
    _write_memory(
        repository,
        "main",
        "lexicalneedle body",
        related=("present", "missing", "unreadable"),
    )
    _write_memory(repository, "present", "present body")
    _write_memory(repository, "unreadable", "unreadable body")
    MemoryIndex(repository.index_path).rebuild(repository)
    (repository.root / "memories" / "unreadable.md").write_bytes(b"not frontmatter\n")

    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1")
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    result = search_vault(
        repository.root, "lexicalneedle", tenant="tenant-a", clearance=clearance
    )
    assert result["results"][0]["related"] == ["present"]


@pytest.mark.parametrize(
    ("privacy", "tags", "legacy", "clearance", "expected"),
    [
        pytest.param(
            "public", ("privacy:local-private",), "public", "public", [], id="tag-private"
        ),
        pytest.param(
            "public",
            ("privacy:not-a-level",),
            "public",
            "public,shared,local-private",
            [],
            id="tag-unknown",
        ),
        pytest.param(None, (), "public", "public", ["main"], id="missing-public-default"),
        pytest.param(None, (), "local-private", "public", [], id="missing-private-default"),
        pytest.param(
            None,
            (),
            "local-private",
            "local-private",
            ["main"],
            id="missing-private-allowed",
        ),
        pytest.param(None, (), "shared", "shared", ["main"], id="missing-shared-default"),
        pytest.param(None, (), "invalid", "local-private", ["main"], id="invalid-default"),
        pytest.param('""', (), "public", "public", [], id="empty-public"),
        pytest.param('""', (), "public", "local-private", ["main"], id="empty-private"),
        pytest.param("none", (), "public", "public", [], id="legacy-none-is-unknown"),
    ],
)
def test_effective_privacy_matches_legacy_path(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    privacy: str | None,
    tags: tuple[str, ...],
    legacy: str,
    clearance: str,
    expected: list[str],
) -> None:
    repository = _repository(tmp_path, legacy_privacy=legacy)
    _write_memory(repository, "main", "lexicalneedle body")
    MemoryIndex(repository.index_path).rebuild(repository)
    _write_memory(
        repository,
        "main",
        "lexicalneedle body",
        privacy=privacy,
        tags=tags,
    )
    monkeypatch.delenv("MEMFW_CATALOG_DB", raising=False)
    monkeypatch.delenv("MEMFW_CATALOG_ADMIT_FTS", raising=False)
    legacy_result = _ids(
        search_vault(repository.root, "lexicalneedle", tenant="tenant-a", clearance=clearance)
    )
    assert legacy_result == expected

    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_FTS", "1")
    catalog_result = _ids(
        search_vault(repository.root, "lexicalneedle", tenant="tenant-a", clearance=clearance)
    )
    assert catalog_result == expected

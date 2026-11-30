"""rev39 read-time placement contract tests; synthetic data only."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest
from memfw_catalog import CatalogBuilder
from memfw_catalog.cli import main as catalog_cli
from memfw_catalog.registration import retrieval_health
from memfw_catalog.store import catalog_status, create_schema, export_hash

from memfw.core.repository import Repository
from memfw.index import MemoryIndex
from memfw.mcp.server import Gateway
from memfw.runtime import Runtime

_PLACEMENT_ENV = (
    "MEMFW_CATALOG_PLACEMENT",
    "MEMFW_CATALOG_PLACEMENT_EXPLAINS_DEGREE",
    "MEMFW_CATALOG_PLACEMENT_EXPLAINS_TARGETS",
)
_COUNTS = {
    "catalog": 4,
    "metacognitive": 2,
    "ordinary": 3,
    "unclassified": 5,
}


@pytest.fixture(autouse=True)
def _clear_placement_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in _PLACEMENT_ENV:
        monkeypatch.delenv(name, raising=False)


def _summary(
    counts: dict[str, int] | None = None, *, degree: int = 3, targets: int = 3
) -> dict[str, object]:
    actual = _COUNTS if counts is None else counts
    return {
        "schema": "catalog-placement/1",
        "origin": "authored",
        "thresholds": {"explains_degree": degree, "explains_targets": targets},
        "total": sum(actual.values()),
        "counts": actual,
    }


def _add_object(connection: sqlite3.Connection, ref: str, kind: str) -> None:
    connection.execute(
        """
        INSERT INTO objects(
            ref, kind, tenant, privacy, content_hash, input_hash,
            source_path, source_mtime, metadata
        ) VALUES (?, ?, '', 'public', ?, ?, NULL, NULL, '{}')
        """,
        (ref, kind, "0" * 64, "1" * 64),
    )


def _add_link(
    connection: sqlite3.Connection,
    relation: str,
    src: str,
    dst: str,
    dst_kind: str,
    origin: str = "authored",
) -> None:
    connection.execute(
        """
        INSERT INTO links(
            relation, src, dst, src_kind, dst_kind, origin, weight,
            evidence, valid_from, valid_to, epistemic_max
        ) VALUES (?, ?, ?, 'memory', ?, ?, 1.0, '{}', NULL, NULL, NULL)
        """,
        (relation, src, dst, dst_kind, origin),
    )


def _catalog(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        create_schema(connection)
        # A keyless synthetic links table permits duplicate destinations so the
        # degree/distinct-target distinction is exercised directly.
        connection.execute("DROP TABLE links")
        connection.execute(
            """
            CREATE TABLE links (
                relation TEXT, src TEXT, dst TEXT, src_kind TEXT, dst_kind TEXT,
                origin TEXT, weight REAL, evidence TEXT, valid_from TEXT,
                valid_to TEXT, epistemic_max TEXT
            )
            """
        )
        memories = [
            "catalog-cites",
            "catalog-promoted",
            "catalog-answered",
            "catalog-precedence",
            "meta-exact",
            "meta-sections",
            "low-degree",
            "low-targets",
            "about-only",
            "answered-card",
            "explains-card",
            "candidate-derived-only",
            "self-only",
            "ordinary",
            "tombstoned",
        ]
        for memory_id in memories:
            _add_object(connection, f"mem:{memory_id}", "memory")
        _add_object(connection, "mem:event", "event")
        _add_object(connection, "kh:note.md", "note")
        _add_object(connection, "card:answer", "card")
        _add_object(connection, "concept:topic", "concept")

        _add_link(connection, "cites", "mem:catalog-cites", "kh:note.md", "note")
        _add_link(
            connection, "promoted_from", "mem:catalog-promoted", "kh:note.md", "note"
        )
        _add_link(
            connection, "answered_by", "mem:catalog-answered", "kh:note.md", "note"
        )
        _add_link(
            connection, "answered_by", "mem:catalog-precedence", "kh:note.md", "note"
        )
        for index in range(3):
            _add_link(
                connection,
                "explains",
                "mem:catalog-precedence",
                f"kh:note.md#precedence-{index}",
                "note",
            )
            _add_link(
                connection,
                "explains",
                "mem:meta-sections",
                f"kh:note.md#section-{index}",
                "note",
            )
        for dst, dst_kind in (("mem:a", "memory"), ("mem:b", "memory"), ("kh:n", "note")):
            _add_link(connection, "explains", "mem:meta-exact", dst, dst_kind)
        for dst in ("mem:a", "mem:b"):
            _add_link(connection, "explains", "mem:low-degree", dst, "memory")
        for _ in range(3):
            _add_link(connection, "explains", "mem:low-targets", "kh:note.md", "note")
        _add_link(connection, "about", "mem:about-only", "concept:topic", "concept")
        _add_link(connection, "answered_by", "mem:answered-card", "card:answer", "card")
        _add_link(connection, "explains", "mem:explains-card", "card:answer", "card")
        for origin in ("candidate", "derived"):
            for index in range(4):
                _add_link(
                    connection,
                    "explains",
                    "mem:candidate-derived-only",
                    f"kh:note.md#{origin}-{index}",
                    "note",
                    origin,
                )
            _add_link(
                connection,
                "cites",
                "mem:candidate-derived-only",
                "kh:note.md",
                "note",
                origin,
            )
        _add_link(connection, "explains", "mem:self-only", "mem:self-only", "memory")
        _add_link(connection, "cites", "mem:tombstoned", "kh:note.md", "note")
        _add_link(connection, "cites", "mem:event", "kh:note.md", "note")
        connection.execute(
            "INSERT INTO tombstones(ref, reason, time) VALUES (?, 'deleted', ?)",
            ("mem:tombstoned", "2026-01-01T00:00:00Z"),
        )


def _empty_catalog(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        create_schema(connection)


def _add_projections(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        for name in ("other", "shadow"):
            connection.execute(
                """
                INSERT INTO projections(
                    name, kind_set, generation, built_at, authority_head,
                    embedder_fingerprint, counts, status
                ) VALUES (?, '["memory"]', 1, '2026-01-01T00:00:00Z',
                          'head', 'fingerprint', ?, 'ok')
                """,
                (name, json.dumps({"admitted": 7, "skipped": {"policy": 2}})),
            )


def _legacy_health() -> list[dict[str, object]]:
    return [
        {
            "name": name,
            "kind_set": ["memory"],
            "generation": 1,
            "built_at": "2026-01-01T00:00:00Z",
            "authority_head": "head",
            "embedder_fingerprint": "fingerprint",
            "counts": {"admitted": 7, "skipped": {"policy": 2}},
            "status": "ok",
            "fresh": False,
        }
        for name in ("other", "shadow")
    ]


def test_rule_matrix_precedence_duplicates_exclusions_and_readonly_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "catalog.sqlite3"
    _catalog(database)
    monkeypatch.setenv("MEMFW_CATALOG_PLACEMENT", "1")
    before = database.read_bytes()
    before_hash = export_hash(database)

    status = catalog_status(database)

    assert status["placement"] == _summary()
    assert sum(status["placement"]["counts"].values()) == status["placement"]["total"] == 14
    assert database.read_bytes() == before
    assert export_hash(database) == before_hash
    assert not Path(f"{database}-wal").exists()
    assert not Path(f"{database}-shm").exists()


@pytest.mark.parametrize(
    ("degree", "targets", "counts"),
    [
        (2, 2, {"catalog": 4, "metacognitive": 3, "ordinary": 3, "unclassified": 4}),
        (4, 2, {"catalog": 4, "metacognitive": 0, "ordinary": 3, "unclassified": 7}),
        (1, 1, {"catalog": 4, "metacognitive": 4, "ordinary": 3, "unclassified": 3}),
    ],
)
def test_threshold_boundaries_and_actual_values(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    degree: int,
    targets: int,
    counts: dict[str, int],
) -> None:
    database = tmp_path / "catalog.sqlite3"
    _catalog(database)
    monkeypatch.setenv("MEMFW_CATALOG_PLACEMENT", "1")
    monkeypatch.setenv("MEMFW_CATALOG_PLACEMENT_EXPLAINS_DEGREE", str(degree))
    monkeypatch.setenv("MEMFW_CATALOG_PLACEMENT_EXPLAINS_TARGETS", str(targets))

    assert catalog_status(database)["placement"] == _summary(
        counts, degree=degree, targets=targets
    )


@pytest.mark.parametrize("value", ["", "0", "-1", "+1", "1.0", " 1", "abc", "１"])
@pytest.mark.parametrize("name", _PLACEMENT_ENV[1:])
def test_invalid_thresholds_have_fixed_configuration_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    database = tmp_path / "catalog.sqlite3"
    _empty_catalog(database)
    _add_projections(database)
    monkeypatch.setenv("MEMFW_CATALOG_PLACEMENT", "1")
    monkeypatch.setenv(name, value)

    with pytest.raises(ValueError, match="^placement_config$"):
        catalog_status(database)
    with pytest.raises(ValueError, match="^placement_config$"):
        retrieval_health(database)


def test_missing_database_has_empty_status_summary_and_no_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "missing.sqlite3"
    monkeypatch.setenv("MEMFW_CATALOG_PLACEMENT", "1")

    status = catalog_status(database)
    empty = {"catalog": 0, "metacognitive": 0, "ordinary": 0, "unclassified": 0}
    assert status["exists"] is False
    assert status["placement"] == _summary(empty)
    assert not database.exists()
    with pytest.raises(FileNotFoundError):
        retrieval_health(database)
    assert not database.exists()


def test_default_off_status_dict_and_cli_json_are_legacy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    database = tmp_path / "catalog.sqlite3"
    _empty_catalog(database)
    monkeypatch.setenv("MEMFW_CATALOG_PLACEMENT_EXPLAINS_DEGREE", "invalid")
    expected = {
        "exists": True,
        "schema_version": 3,
        "authority_head": None,
        "generation": 0,
        "counts": {
            "objects": 0,
            "links": 0,
            "legacy_ids": 0,
            "projections": 0,
            "tombstones": 0,
        },
        "projections": [],
    }

    assert catalog_status(database) == expected
    assert catalog_cli(["status", "--db", str(database)]) == 0
    assert capsys.readouterr().out == json.dumps(expected, ensure_ascii=False) + "\n"


def test_retrieval_health_only_changes_shadow_and_preserves_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "catalog.sqlite3"
    _catalog(database)
    _add_projections(database)
    assert retrieval_health(database) == _legacy_health()
    monkeypatch.setenv("MEMFW_CATALOG_PLACEMENT", "1")
    before = database.read_bytes()
    before_hash = export_hash(database)

    enabled = retrieval_health(database)

    assert enabled[0] == _legacy_health()[0]
    assert enabled[1] == _legacy_health()[1] | {"placement": _summary()}
    assert len(enabled) == 2
    assert enabled[0]["counts"] == enabled[1]["counts"] == {
        "admitted": 7,
        "skipped": {"policy": 2},
    }
    assert database.read_bytes() == before
    assert export_hash(database) == before_hash


def test_retrieval_health_without_shadow_never_reads_placement_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "catalog.sqlite3"
    _empty_catalog(database)
    _add_projections(database)
    with sqlite3.connect(database) as connection:
        connection.execute("DELETE FROM projections WHERE name = 'shadow'")
        connection.execute("DROP TABLE links")
    monkeypatch.setenv("MEMFW_CATALOG_PLACEMENT", "1")

    assert retrieval_health(database) == [_legacy_health()[0]]

    with sqlite3.connect(database) as connection:
        connection.execute(
            """
            INSERT INTO projections(
                name, kind_set, generation, built_at, authority_head,
                embedder_fingerprint, counts, status
            )
            SELECT 'shadow', kind_set, generation, built_at, authority_head,
                   embedder_fingerprint, counts, status
            FROM projections WHERE name = 'other'
            """
        )
    with pytest.raises(sqlite3.OperationalError, match="no such table: links"):
        retrieval_health(database)


def _search_vault(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Repository, Path]:
    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("Synthetic", "searchable synthetic body", memory_id="hit")
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(repository.root).build(database)
    monkeypatch.setenv("MEMFW_CATALOG_DB", str(database))
    monkeypatch.setenv("MEMFW_RECORD_ACCESS", "0")
    MemoryIndex(repository.index_path).rebuild(repository)
    return repository, database


def _freeze_recall_timer(monkeypatch: pytest.MonkeyPatch) -> None:
    from memfw.recall import Coordinator

    class FixedTimerCoordinator(Coordinator):
        def __init__(self, *args: object, **kwargs: object) -> None:
            super().__init__(*args, timer=lambda: 0.0, **kwargs)

    monkeypatch.setattr("memfw.recall.Coordinator", FixedTimerCoordinator)


def _serialized(payload: dict[str, object]) -> bytes:
    return (
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode()


def _assert_complete_search_payload(payload: dict[str, object]) -> None:
    assert payload["results"]
    assert "errors" in payload
    assert payload["retrieval_health"]["projections"]
    assert all(row["providers"] for row in payload["results"])
    assert all(
        "placement" not in row for row in payload["retrieval_health"]["projections"]
    )


def test_runtime_full_search_response_is_byte_identical_off_and_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, _ = _search_vault(tmp_path, monkeypatch)
    _freeze_recall_timer(monkeypatch)
    runtime = Runtime(
        repository.root,
        tenant="",
        allowed_sources=(),
        embedder=None,
        entity_enabled=False,
        record_access=False,
    )

    disabled = runtime.search("searchable", mode="two_stage")
    monkeypatch.setenv("MEMFW_CATALOG_PLACEMENT", "1")
    monkeypatch.setenv("MEMFW_CATALOG_PLACEMENT_EXPLAINS_DEGREE", "invalid")
    enabled = runtime.search("searchable", mode="two_stage")

    _assert_complete_search_payload(disabled)
    assert _serialized(enabled) == _serialized(disabled)


def test_mcp_full_serialized_response_is_byte_identical_off_and_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repository, _ = _search_vault(tmp_path, monkeypatch)
    _freeze_recall_timer(monkeypatch)
    gateway = Gateway(
        repository.root,
        tenant="",
        allowed_sources=(),
        embedder=None,
        entity_enabled=False,
    )
    request = {
        "jsonrpc": "2.0",
        "id": 39,
        "method": "tools/call",
        "params": {
            "name": "memory_search",
            "arguments": {"query": "searchable", "mode": "two_stage"},
        },
    }

    gateway.handle(request)
    disabled = capsys.readouterr().out.encode()
    monkeypatch.setenv("MEMFW_CATALOG_PLACEMENT", "1")
    monkeypatch.setenv("MEMFW_CATALOG_PLACEMENT_EXPLAINS_TARGETS", "invalid")
    gateway.handle(request)
    enabled = capsys.readouterr().out.encode()

    envelope = json.loads(disabled)
    payload = json.loads(envelope["result"]["content"][0]["text"])
    _assert_complete_search_payload(payload)
    assert enabled == disabled

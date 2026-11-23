"""rev35 replayable tombstones for privacy and lifecycle transitions."""

from __future__ import annotations

import hashlib
import itertools
import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from memfw_catalog.builder import CatalogBuilder
from memfw_catalog.store import export_bytes

from memfw.core.catalog_admit import active_tombstones
from memfw.core.repository import Repository

REF = "mem:live"
FIRST_TIME = "2026-01-01T00:00:00Z"
SECOND_TIME = "2026-02-01T00:00:00Z"
THIRD_TIME = "2026-03-01T00:00:00Z"


def _memory(root: Path, *, privacy: str = "public", lifecycle: str = "active") -> str:
    path = root / "memories" / "live.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n"
        "id: live\n"
        "title: Synthetic memory\n"
        "type: memory\n"
        "tenant: tenant-a\n"
        f"privacy: {privacy}\n"
        "status: confirmed\n"
        f"lifecycle: {lifecycle}\n"
        "---\n\n"
        "Synthetic body\n",
        encoding="utf-8",
    )
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _admission_details(
    *,
    privacy: str = "public",
    lifecycle: str = "active",
    superseded_by: str = "",
    valid_to: str = "",
) -> dict[str, object]:
    return {
        "admission_snapshot": 1,
        "privacy": privacy,
        "lifecycle": lifecycle,
        "superseded_by": superseded_by,
        "valid_to": valid_to,
    }


def _event(
    kind: str,
    timestamp: str,
    after_hash: str | None = None,
    details: dict[str, object] | None = None,
) -> dict[str, object]:
    event: dict[str, object] = {
        "kind": kind,
        "memory_id": "live",
        "timestamp": timestamp,
    }
    if after_hash is not None:
        event["after_hash"] = after_hash
    if details is not None:
        event["details"] = details
    return event


def _write_events(root: Path, events: list[dict[str, object]]) -> None:
    (root / "events.jsonl").write_text(
        "".join(json.dumps(event) + "\n" for event in events),
        encoding="utf-8",
    )


def _rows(database: Path) -> list[tuple[str, str, str]]:
    with sqlite3.connect(database) as connection:
        return list(
            connection.execute(
                "SELECT ref, reason, time FROM tombstones ORDER BY ref, time, reason"
            )
        )


def _assert_incremental_matches_fresh(root: Path, incremental: Path, fresh: Path) -> None:
    exported = export_bytes(incremental)
    CatalogBuilder(root).build(incremental)
    assert export_bytes(incremental) == exported
    CatalogBuilder(root).build(fresh)
    assert export_bytes(fresh) == exported


def _repository(root: Path) -> Repository:
    ticks = itertools.count()
    identifiers = itertools.count()
    return Repository(
        root,
        clock=lambda: datetime(2026, 1, 1, tzinfo=UTC) + timedelta(seconds=next(ticks)),
        id_factory=lambda: f"synthetic-{next(identifiers)}",
    )


def _event_times(root: Path) -> list[str]:
    lines = (root / "events.jsonl").read_text(encoding="utf-8").splitlines()
    return [str(json.loads(line)["timestamp"]) for line in lines]


def _last_event_time(root: Path) -> str:
    return _event_times(root)[-1]


@pytest.mark.parametrize("kind", ["update", "external_edit"])
@pytest.mark.parametrize(
    ("privacy", "lifecycle", "reason"),
    [("local-private", "active", "privacy"), ("public", "retired", "retired")],
)
def test_inadmissible_update_produces_replayable_tombstone(
    tmp_path: Path, kind: str, privacy: str, lifecycle: str, reason: str
) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    snapshot = _memory(root)
    _write_events(
        root,
        [
            _event("create", FIRST_TIME),
            _event(
                kind,
                SECOND_TIME,
                snapshot,
                _admission_details(privacy=privacy, lifecycle=lifecycle),
            ),
        ],
    )
    incremental = tmp_path / "incremental.sqlite3"

    CatalogBuilder(root).build(incremental)

    assert _rows(incremental) == [(REF, reason, SECOND_TIME)]
    marker = active_tombstones(incremental)[REF]
    assert marker.reason == reason
    assert marker.time.isoformat() == "2026-02-01T00:00:00+00:00"
    _assert_incremental_matches_fresh(root, incremental, tmp_path / "fresh.sqlite3")


@pytest.mark.parametrize("kind", ["update", "external_edit", "memory_restore"])
def test_replayable_restore_clears_state_transition_tombstone(tmp_path: Path, kind: str) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    private_snapshot = _memory(root, privacy="local-private")
    _write_events(
        root,
        [
            _event(
                "update",
                SECOND_TIME,
                private_snapshot,
                _admission_details(privacy="local-private"),
            )
        ],
    )
    incremental = tmp_path / "incremental.sqlite3"
    builder = CatalogBuilder(root)
    builder.build(incremental)
    assert _rows(incremental) == [(REF, "privacy", SECOND_TIME)]

    restore_snapshot = None
    restore_details = None
    if kind != "memory_restore":
        restore_snapshot = _memory(root)
        restore_details = _admission_details()
    _write_events(
        root,
        [
            _event(
                "update",
                SECOND_TIME,
                private_snapshot,
                _admission_details(privacy="local-private"),
            ),
            _event(kind, THIRD_TIME, restore_snapshot, restore_details),
        ],
    )
    builder.build(incremental)

    assert _rows(incremental) == []
    assert active_tombstones(incremental) == {}
    _assert_incremental_matches_fresh(root, incremental, tmp_path / "fresh.sqlite3")


def test_out_of_order_private_update_cannot_clear_newer_delete(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    snapshot = _memory(root)
    _write_events(
        root,
        [
            _event("delete", THIRD_TIME),
            _event(
                "external_edit",
                SECOND_TIME,
                snapshot,
                _admission_details(privacy="local-private"),
            ),
        ],
    )
    incremental = tmp_path / "incremental.sqlite3"

    CatalogBuilder(root).build(incremental)

    assert _rows(incremental) == [
        (REF, "privacy", SECOND_TIME),
        (REF, "deleted", THIRD_TIME),
    ]
    marker = active_tombstones(incremental)[REF]
    assert marker.reason == "deleted"
    assert marker.time.isoformat() == "2026-03-01T00:00:00+00:00"
    _assert_incremental_matches_fresh(root, incremental, tmp_path / "fresh.sqlite3")


def test_private_retired_update_preserves_both_reasons_at_same_time(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    snapshot = _memory(root)
    _write_events(
        root,
        [
            _event(
                "update",
                SECOND_TIME,
                snapshot,
                _admission_details(privacy="local-private", lifecycle="retired"),
            )
        ],
    )
    incremental = tmp_path / "incremental.sqlite3"

    CatalogBuilder(root).build(incremental)

    assert _rows(incremental) == [
        (REF, "privacy", SECOND_TIME),
        (REF, "retired", SECOND_TIME),
    ]
    _assert_incremental_matches_fresh(root, incremental, tmp_path / "fresh.sqlite3")


def test_each_update_replays_only_its_own_snapshot(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    old_public_snapshot = _memory(root)
    current_private_snapshot = _memory(root, privacy="local-private")
    _write_events(
        root,
        [
            _event("update", FIRST_TIME, old_public_snapshot, _admission_details()),
            _event(
                "external_edit",
                SECOND_TIME,
                current_private_snapshot,
                _admission_details(privacy="local-private"),
            ),
        ],
    )
    incremental = tmp_path / "incremental.sqlite3"

    CatalogBuilder(root).build(incremental)

    assert _rows(incremental) == [(REF, "privacy", SECOND_TIME)]
    _assert_incremental_matches_fresh(root, incremental, tmp_path / "fresh.sqlite3")


@pytest.mark.parametrize(
    ("recorded_privacy", "unedited_privacy", "expected"),
    [
        ("public", "local-private", []),
        (
            "local-private",
            "public",
            [(REF, "deleted", FIRST_TIME), (REF, "privacy", SECOND_TIME)],
        ),
    ],
)
def test_unrecorded_file_edit_cannot_rewrite_event_history(
    tmp_path: Path,
    recorded_privacy: str,
    unedited_privacy: str,
    expected: list[tuple[str, str, str]],
) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    recorded_snapshot = _memory(root, privacy=recorded_privacy)
    _memory(root, privacy=unedited_privacy)
    _write_events(
        root,
        [
            _event("delete", FIRST_TIME),
            _event(
                "update",
                SECOND_TIME,
                recorded_snapshot,
                _admission_details(privacy=recorded_privacy),
            ),
        ],
    )
    incremental = tmp_path / "incremental.sqlite3"

    CatalogBuilder(root).build(incremental)

    assert _rows(incremental) == expected
    _assert_incremental_matches_fresh(root, incremental, tmp_path / "fresh.sqlite3")


def test_unrecorded_public_edit_preserves_privacy_for_incremental_and_fresh(
    tmp_path: Path,
) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    private_snapshot = _memory(root, privacy="local-private")
    _write_events(
        root,
        [
            _event(
                "update",
                SECOND_TIME,
                private_snapshot,
                _admission_details(privacy="local-private"),
            )
        ],
    )
    incremental = tmp_path / "incremental.sqlite3"
    builder = CatalogBuilder(root)
    builder.build(incremental)
    assert _rows(incremental) == [(REF, "privacy", SECOND_TIME)]

    _memory(root)
    builder.build(incremental)

    assert _rows(incremental) == [(REF, "privacy", SECOND_TIME)]
    fresh = tmp_path / "fresh.sqlite3"
    CatalogBuilder(root).build(fresh)
    assert export_bytes(fresh) == export_bytes(incremental)


def test_missing_object_old_update_after_delete_is_noop(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _write_events(
        root,
        [
            _event("delete", FIRST_TIME),
            _event("update", SECOND_TIME, "0" * 64),
        ],
    )
    incremental = tmp_path / "incremental.sqlite3"

    CatalogBuilder(root).build(incremental)

    assert _rows(incremental) == [(REF, "deleted", FIRST_TIME)]
    _assert_incremental_matches_fresh(root, incremental, tmp_path / "fresh.sqlite3")


def test_event_snapshot_replays_without_current_object(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _write_events(
        root,
        [
            _event(
                "update",
                SECOND_TIME,
                "f" * 64,
                _admission_details(privacy="local-private"),
            )
        ],
    )
    incremental = tmp_path / "incremental.sqlite3"

    CatalogBuilder(root).build(incremental)

    assert _rows(incremental) == [(REF, "privacy", SECOND_TIME)]
    _assert_incremental_matches_fresh(root, incremental, tmp_path / "fresh.sqlite3")


@pytest.mark.parametrize("after_hash", [None, "", "not-a-sha256", "0" * 64 + "A"])
def test_invalid_after_hash_is_noop(tmp_path: Path, after_hash: str | None) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _memory(root)
    _write_events(
        root,
        [
            _event("delete", FIRST_TIME),
            _event(
                "external_edit",
                SECOND_TIME,
                after_hash,
                _admission_details(privacy="local-private"),
            ),
        ],
    )
    incremental = tmp_path / "incremental.sqlite3"

    CatalogBuilder(root).build(incremental)

    assert _rows(incremental) == [(REF, "deleted", FIRST_TIME)]
    _assert_incremental_matches_fresh(root, incremental, tmp_path / "fresh.sqlite3")


def test_old_update_without_admission_snapshot_is_noop(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    snapshot = _memory(root, privacy="local-private")
    _write_events(
        root,
        [
            _event("delete", FIRST_TIME),
            _event("update", SECOND_TIME, snapshot),
        ],
    )
    incremental = tmp_path / "incremental.sqlite3"

    CatalogBuilder(root).build(incremental)

    assert _rows(incremental) == [(REF, "deleted", FIRST_TIME)]
    _assert_incremental_matches_fresh(root, incremental, tmp_path / "fresh.sqlite3")


def _assert_snapshot_outcome(
    tmp_path: Path,
    details: dict[str, object],
    expected: list[tuple[str, str, str]],
) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _memory(root)
    _write_events(
        root,
        [
            _event("delete", FIRST_TIME),
            _event("update", SECOND_TIME, "f" * 64, details),
        ],
    )
    incremental = tmp_path / "incremental.sqlite3"

    CatalogBuilder(root).build(incremental)

    assert _rows(incremental) == expected
    _assert_incremental_matches_fresh(root, incremental, tmp_path / "fresh.sqlite3")


@pytest.mark.parametrize("field", ["privacy", "lifecycle", "superseded_by", "valid_to"])
def test_snapshot_missing_required_field_is_noop(tmp_path: Path, field: str) -> None:
    details = _admission_details()
    del details[field]
    _assert_snapshot_outcome(tmp_path, details, [(REF, "deleted", FIRST_TIME)])


@pytest.mark.parametrize("field", ["privacy", "lifecycle", "superseded_by", "valid_to"])
def test_snapshot_wrong_field_type_is_noop(tmp_path: Path, field: str) -> None:
    details = _admission_details()
    details[field] = None
    _assert_snapshot_outcome(tmp_path, details, [(REF, "deleted", FIRST_TIME)])


@pytest.mark.parametrize("version", [True, "1"])
def test_snapshot_invalid_version_is_noop(tmp_path: Path, version: object) -> None:
    details = _admission_details()
    details["admission_snapshot"] = version
    _assert_snapshot_outcome(tmp_path, details, [(REF, "deleted", FIRST_TIME)])


@pytest.mark.parametrize(
    ("field", "value", "reason"),
    [
        ("privacy", "unknown-privacy", "privacy"),
        ("lifecycle", "unknown-lifecycle", "lifecycle_unknown"),
        ("superseded_by", "not a valid object ref", "superseded"),
        ("valid_to", "not-a-time", "expiry_unparsable"),
    ],
)
def test_semantically_invalid_snapshot_withdraws_without_restoring(
    tmp_path: Path, field: str, value: str, reason: str
) -> None:
    details = _admission_details(**{field: value})
    _assert_snapshot_outcome(
        tmp_path,
        details,
        [(REF, "deleted", FIRST_TIME), (REF, reason, SECOND_TIME)],
    )


def test_supersede_event_produces_retired_tombstone(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    root.mkdir()
    _write_events(root, [_event("supersede", SECOND_TIME)])
    incremental = tmp_path / "incremental.sqlite3"

    CatalogBuilder(root).build(incremental)

    assert _rows(incremental) == [(REF, "retired", SECOND_TIME)]
    _assert_incremental_matches_fresh(root, incremental, tmp_path / "fresh.sqlite3")


def test_repository_update_snapshots_drive_privacy_and_restore(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    repository = _repository(root)
    repository.init()
    repository.add("Synthetic", "Synthetic body", memory_id="live", privacy="public")
    repository.update("live", privacy="local-private")
    incremental = tmp_path / "incremental.sqlite3"
    builder = CatalogBuilder(root)

    builder.build(incremental)

    private_event = repository.events()[-1]
    assert private_event.details == _admission_details(privacy="local-private", lifecycle="")
    assert _rows(incremental) == [(REF, "privacy", _last_event_time(root))]

    repository.update("live", privacy="public")
    builder.build(incremental)

    assert repository.events()[-1].details == _admission_details(lifecycle="")
    assert _rows(incremental) == []
    _assert_incremental_matches_fresh(root, incremental, tmp_path / "fresh.sqlite3")


def test_repository_supersede_retires_old_ref_after_update(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    repository = _repository(root)
    repository.init()
    old = repository.add("Synthetic", "Old body", memory_id="live", privacy="public")
    new = repository.supersede(old.id, "Synthetic v2", "New body", memory_id_new="replacement")
    incremental = tmp_path / "incremental.sqlite3"

    CatalogBuilder(root).build(incremental)

    update_event = repository.events()[-2]
    retired = repository.get(old.id)
    assert update_event.details == _admission_details(
        lifecycle="",
        superseded_by=new.id,
        valid_to=retired.valid_to.isoformat() if retired.valid_to else "",
    )
    update_time, supersede_time = _event_times(root)[-2:]
    assert _rows(incremental) == [
        (REF, "expired", update_time),
        (REF, "superseded", update_time),
        (REF, "retired", supersede_time),
    ]
    _assert_incremental_matches_fresh(root, incremental, tmp_path / "fresh.sqlite3")


def test_repository_supersede_internal_update_alone_is_fully_replayed(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    repository = _repository(root)
    repository.init()
    old = repository.add("Synthetic", "Old body", memory_id="live", privacy="public")
    repository.supersede(old.id, "Synthetic v2", "New body", memory_id_new="replacement")
    events_path = root / "events.jsonl"
    lines = events_path.read_bytes().splitlines(keepends=True)
    events_path.write_bytes(b"".join(lines[:-1]))
    incremental = tmp_path / "incremental.sqlite3"

    CatalogBuilder(root).build(incremental)

    update_time = _last_event_time(root)
    assert _rows(incremental) == [
        (REF, "expired", update_time),
        (REF, "superseded", update_time),
    ]
    _assert_incremental_matches_fresh(root, incremental, tmp_path / "fresh.sqlite3")

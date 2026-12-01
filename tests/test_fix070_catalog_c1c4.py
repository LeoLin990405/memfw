"""fix070 catalog group, Leo 2026-11-25 rulings C1 and C4 (synthetic data, tmp_path only).

C1 catalog-v1 §4 + §6.4 "Legacy-value mapping": an ObjectRecord whose privacy is
   absent, null or empty is public in the resolve stage; the legacy
   ``privacy_class=None`` is fed as ``unknown`` and stays ``filtered_privacy``.
C4 catalog-store-v1 §6: a candidate-sidecar ``evidence`` that is not a JSON
   object fails the build; K3 imports keep their array evidence (§3.2).
"""

from __future__ import annotations

import json
import sqlite3
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

_ROOT = Path(__file__).resolve().parents[1]
for _pkg in ("memfw-catalog-contract", "memfw-catalog"):
    _src = str(_ROOT / "packages" / _pkg / "src")
    if _src not in sys.path:
        sys.path.insert(0, _src)

from memfw_catalog.builder import CatalogBuilder, CatalogError  # noqa: E402
from memfw_catalog.store import export_catalog  # noqa: E402
from memfw_catalog_contract import admit  # noqa: E402

NOW = datetime(2026, 1, 1, tzinfo=UTC)
MISSING = object()
RESOLVE = {"name": "projection", "stage": "resolve", "now": NOW}


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    for key in ("MEMFW_CATALOG_ADMIT_QMD", "MEMFW_CATALOG_DB"):
        monkeypatch.delenv(key, raising=False)


def _record(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "ref": "mem:alpha",
        "kind": "memory",
        "tenant": "",
        "source": "",
        "privacy": "public",
        "status": "unconfirmed",
        "lifecycle": "active",
        "tier": "hot",
        "is_stub": False,
        "layer": "current",
        "lifecycle_join": "ok",
        "join_status": "ok",
        "tags": (),
    }
    for key, value in overrides.items():
        if value is MISSING:
            base.pop(key, None)
        else:
            base[key] = value
    return base


def _v(obj: dict[str, Any], profile: Any) -> tuple[Any, tuple[str, ...], float]:
    verdict = admit(obj, profile)
    return verdict.reason, tuple(verdict.labels), verdict.weight


# --------------------------------------------------------------------------- C1


@pytest.mark.parametrize("value", [MISSING, None, ""], ids=["missing", "null", "empty"])
@pytest.mark.parametrize("off_host", [False, True])
def test_c1_resolve_absent_privacy_is_public(value: Any, off_host: bool) -> None:
    prof = {**RESOLVE, "off_host": off_host}
    got = _v(_record(privacy=value), prof)
    assert got == _v(_record(privacy="public"), prof)
    assert got[0] is None


@pytest.mark.parametrize("value", [MISSING, None, ""], ids=["missing", "null", "empty"])
def test_c1_resolve_absent_privacy_matches_compat_strict_and_build(value: Any) -> None:
    for prof in (
        {"name": "compat", "now": NOW, "check_privacy": True},
        {"name": "strict", "now": NOW},
        {"name": "projection", "stage": "build", "off_host": True},
        RESOLVE,
    ):
        assert _v(_record(privacy=value), prof)[0] is None, prof


@pytest.mark.parametrize("value", [MISSING, None])
def test_c1_absent_privacy_still_loses_to_a_private_tag(value: Any) -> None:
    obj = _record(privacy=value, tags=("sensitivity:private",))
    assert _v(obj, RESOLVE)[0] == "filtered_privacy"
    cleared = {**RESOLVE, "clearance": ("none", "local-private")}
    assert _v(obj, cleared) == (None, ("privacy:local-private",), 1.0)


@pytest.mark.parametrize("privacy", ["unknown", "local-private", "mystery"])
def test_c1_resolve_unknown_and_private_still_filtered(privacy: str) -> None:
    assert _v(_record(privacy=privacy), RESOLVE)[0] == "filtered_privacy"


def test_c1_legacy_none_class_is_fed_as_unknown_by_the_qmd_caller(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from memfw import projection

    seen: list[Any] = []
    real = projection._catalog_object_record

    def spy(record: Any, **kwargs: Any) -> Any:
        obj = real(record, **kwargs)
        seen.append(obj)
        return obj

    monkeypatch.setattr(projection, "_catalog_object_record", spy)
    monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
    record = {
        "id": "m-a",
        "join_status": "ok",
        "is_stub": False,
        "tier": "hot",
        "privacy_class": None,
        "tenant": "",
        "lifecycle": "active",
        "valid_to": None,
        "valid_until": None,
        "superseded_by": None,
        "status": "unconfirmed",
        "layer": "current",
        "epistemic": None,
        "causal": None,
    }
    got = projection.filter_decision(record, projection.FilterSettings(now=NOW), tombstones={})
    assert got == ("filtered_privacy", [])
    assert seen and seen[-1].privacy == "unknown"
    kept = projection.filter_decision(
        {**record, "privacy_class": "none"}, projection.FilterSettings(now=NOW), tombstones={}
    )
    assert kept == (None, [])


# --------------------------------------------------------------------------- C4


def _vault(root: Path, candidate: dict[str, Any] | None) -> None:
    memories = root / "memories"
    memories.mkdir(parents=True)
    for memory_id in ("mem-one", "mem-two"):
        (memories / f"{memory_id}.md").write_text(
            "---\n"
            f"id: {memory_id}\n"
            "title: Synthetic memory\n"
            "type: memory\n"
            "tenant: tenant-a\n"
            "privacy: public\n"
            "status: confirmed\n"
            "lifecycle: active\n"
            "tier: hot\n"
            "is_stub: false\n"
            "layer: current\n"
            "evidence: [mem:mem-two]\n"
            f"tags: [fleet_path:synthetic/{memory_id}]\n"
            "---\n\nsynthetic body\n",
            encoding="utf-8",
        )
    if candidate is not None:
        links = root / "_candidates" / "links"
        links.mkdir(parents=True)
        (links / "synthetic.jsonl").write_text(json.dumps(candidate) + "\n", encoding="utf-8")


def _candidate(evidence: Any) -> dict[str, Any]:
    return {
        "relation": "related",
        "src": "mem:mem-one",
        "dst": "mem:mem-two",
        "origin": "candidate",
        "weight": 0.5,
        "evidence": evidence,
    }


@pytest.mark.parametrize(
    "evidence",
    [[], ["mem:mem-two"], "x", 1, 1.5, True, None],
    ids=["empty-array", "array", "string", "int", "float", "bool", "null"],
)
def test_c4_non_object_candidate_evidence_fails_the_build(tmp_path: Path, evidence: Any) -> None:
    root = tmp_path / "vault"
    _vault(root, _candidate(evidence))
    database = tmp_path / "catalog.sqlite3"
    with pytest.raises(CatalogError, match="invalid_candidate_evidence"):
        CatalogBuilder(root).build(database)
    assert not database.exists()


@pytest.mark.parametrize("evidence", [{}, {"producer": "synthetic"}], ids=["empty", "producer"])
def test_c4_object_candidate_evidence_still_builds(tmp_path: Path, evidence: Any) -> None:
    root = tmp_path / "vault"
    _vault(root, _candidate(evidence))
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(database)
    rows = [row for row in export_catalog(database)["links"] if row["origin"] == "candidate"]
    assert [row["evidence"] for row in rows] == [evidence]


def test_c4_k3_and_memory_array_evidence_stays_allowed(tmp_path: Path) -> None:
    root = tmp_path / "vault"
    _vault(root, _candidate({"producer": "synthetic"}))
    edges = tmp_path / "edges.sqlite3"
    with sqlite3.connect(edges) as connection:
        connection.execute(
            "CREATE TABLE edges(relation,source,target,source_kind,target_kind,field,"
            "source_tenant,target_tenant,source_privacy,target_privacy,valid_from,valid_to,"
            "epistemic_max)"
        )
        connection.execute(
            "INSERT INTO edges VALUES('broader','concept:tool:a','concept:tool:b',"
            "'concept','concept','broader',NULL,NULL,NULL,NULL,NULL,NULL,NULL)"
        )
    connection.close()
    database = tmp_path / "catalog.sqlite3"
    CatalogBuilder(root).build(database, edges_db=edges)
    links = export_catalog(database)["links"]
    authored = [row for row in links if row["relation"] == "broader"]
    assert authored and authored[0]["origin"] == "authored" and authored[0]["evidence"] == []
    memory_field = [
        row for row in links if row["relation"] == "evidence" and row["origin"] != "candidate"
    ]
    assert memory_field and all(row["evidence"] == [] for row in memory_field)

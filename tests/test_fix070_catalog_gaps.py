"""fix070 catalog group: C1, C2, C3, C5 (synthetic data only, everything under tmp_path).

C1 catalog-v1 §4/§6.4  HOLD for absent/None at resolve (§4 vs §6.4 + an existing
                       equivalence test disagree); only the in-repo QMD resolve
                       caller is hardened and the agreed cases are pinned.
C2 catalog-v1 §6       a tenant key the stage ignores raises ValueError.
C3 admit-everywhere §2 a blank join_status never becomes a blank build reason.
C5 memory-knowledge-links-v1 §3  cited-by canonicalizes a legacy ``note:`` ref.
"""

from __future__ import annotations

import json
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

from memfw_catalog_contract import AdmissionProfile, admit  # noqa: E402

NOW = datetime(2026, 1, 1, tzinfo=UTC)
MISSING = object()


@pytest.fixture(autouse=True)
def _isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_DATA_HOME", str(home / ".local" / "share"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    monkeypatch.setenv("XDG_CACHE_HOME", str(home / ".cache"))
    for key in ("MEMFW_CATALOG_ADMIT_QMD", "MEMFW_CATALOG_DB", "MEMFW_KNOWLEDGE_LINKS"):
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


RESOLVE = {"name": "projection", "stage": "resolve", "now": NOW}
BUILD = {"name": "projection", "stage": "build"}


# --------------------------------------------------------------------------- C1


def test_c1_resolve_empty_privacy_is_public() -> None:
    """catalog-v1 §4: an empty legacy privacy is public (already true; pinned)."""
    assert _v(_record(privacy=""), RESOLVE) == _v(_record(privacy="public"), RESOLVE)
    assert _v(_record(privacy=""), RESOLVE)[0] is None


@pytest.mark.parametrize("value", [MISSING, None])
def test_c1_resolve_absent_privacy_still_loses_to_a_private_tag(value: Any) -> None:
    obj = _record(privacy=value, tags=("sensitivity:private",))
    assert _v(obj, RESOLVE)[0] == "filtered_privacy"


@pytest.mark.parametrize("privacy", ["local-private", "mystery"])
def test_c1_resolve_still_refuses_private_and_unknown(privacy: Any) -> None:
    assert _v(_record(privacy=privacy), RESOLVE)[0] == "filtered_privacy"


def test_c1_resolve_non_string_privacy_fails_closed() -> None:
    assert _v(_record(privacy=123), RESOLVE)[0] is not None


def test_c1_resolve_off_host_keeps_public_and_refuses_private() -> None:
    prof = {**RESOLVE, "off_host": True}
    assert _v(_record(privacy=""), prof)[0] is None
    assert _v(_record(privacy="local-private"), prof)[0] == "filtered_privacy"


@pytest.mark.parametrize("privacy_class", [None, 123])
def test_c1_qmd_filter_decision_keeps_failing_closed_on_a_missing_class(
    monkeypatch: pytest.MonkeyPatch, privacy_class: Any
) -> None:
    """The in-repo resolve caller keeps the legacy filter_decision semantics."""

    from memfw.projection import FilterSettings, filter_decision

    record = {
        "id": "m-a",
        "join_status": "ok",
        "is_stub": False,
        "tier": "hot",
        "privacy_class": privacy_class,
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
    settings = FilterSettings(now=NOW)
    for flag in (None, "1"):
        if flag is None:
            monkeypatch.delenv("MEMFW_CATALOG_ADMIT_QMD", raising=False)
            got = filter_decision(record, settings)
        else:
            monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", flag)
            got = filter_decision(record, settings, tombstones={})
        assert got[0] == "filtered_privacy", (flag, got)
        monkeypatch.setenv("MEMFW_CATALOG_ADMIT_QMD", "1")
        assert (
            filter_decision({**record, "privacy_class": "none"}, settings, tombstones={})[0] is None
        )


# --------------------------------------------------------------------------- C2


@pytest.mark.parametrize(
    ("base", "key", "value"),
    [
        (RESOLVE, "tenant", "t1"),
        ({"name": "compat", "now": NOW}, "tenants", ("t1",)),
        ({"name": "strict", "now": NOW}, "tenants", ("t1",)),
        ({"name": "compat", "now": NOW}, "tenants", ()),
    ],
    ids=["resolve-tenant", "compat-tenants", "strict-tenants", "compat-empty-tenants"],
)
def test_c2_an_ignored_tenant_key_raises(base: dict[str, Any], key: str, value: Any) -> None:
    with pytest.raises(ValueError):
        admit(_record(tenant="t1"), {**base, key: value})
    with pytest.raises(ValueError):
        AdmissionProfile(**{**base, key: value})


def test_c2_the_tenant_keys_each_stage_uses_still_work() -> None:
    compat = {"name": "compat", "now": NOW, "tenant": "t1"}
    assert _v(_record(tenant="t1"), compat)[0] is None
    assert _v(_record(tenant=""), compat)[0] == "tenant"
    strict = {"name": "strict", "now": NOW, "tenant": "t1"}
    assert _v(_record(tenant="t1"), strict)[0] is None
    resolve = {**RESOLVE, "tenants": ("t1",)}
    assert _v(_record(tenant="t1"), resolve)[0] is None
    assert _v(_record(tenant=""), resolve)[0] == "filtered_tenant"
    # defaults (Q10, catalog-store-v1 §5): resolve without tenants keeps only "";
    # explicit tenants=("", "fleet") keeps fleet; explicit tenant "" is the default
    assert _v(_record(tenant="fleet"), RESOLVE)[0] == "filtered_tenant"
    assert _v(_record(tenant="fleet"), {**RESOLVE, "tenants": ("", "fleet")})[0] is None
    assert _v(_record(tenant=""), {**RESOLVE, "tenant": ""})[0] is None
    # build has no tenant step (catalog-v1 §6.3). Rejecting a build-stage `tenant`
    # is on HOLD (an in-repo obsidian caller passes it); pin today's behaviour.
    assert _v(_record(tenant="t2"), {**BUILD, "tenant": "t1"})[0] is None


@pytest.mark.parametrize("value", [("t1",), (), ["t1"]], ids=["tuple", "empty", "list"])
def test_c2_build_stage_rejects_tenants(value: Any) -> None:
    # catalog-v1 §6 + §6.3: tenants would be silently ignored by the build chain.
    with pytest.raises(ValueError):
        AdmissionProfile(**{**BUILD, "tenants": value})
    with pytest.raises(ValueError):
        admit(_record(tenant="t1"), {**BUILD, "tenants": value})


# --------------------------------------------------------------------------- C3


@pytest.mark.parametrize("value", ["   ", "\t", ""], ids=["spaces", "tab", "empty"])
@pytest.mark.parametrize("off_host", [False, True])
def test_c3_a_blank_join_status_has_the_fixed_build_reason(value: str, off_host: bool) -> None:
    assert _v(_record(join_status=value), {**BUILD, "off_host": off_host})[0] == "unjoined"


@pytest.mark.parametrize("value", ["   ", "\t"], ids=["spaces", "tab"])
def test_c3_a_blank_excluded_lifecycle_has_the_fixed_build_reason(value: str) -> None:
    profile = {**BUILD, "exclude_lifecycle": (value,)}
    assert _v(_record(lifecycle=value), profile)[0] == "lifecycle"


def test_c3_a_named_excluded_lifecycle_is_still_the_build_reason() -> None:
    assert _v(_record(lifecycle="retired"), BUILD)[0] == "retired"
    assert _v(_record(lifecycle="active"), BUILD)[0] is None


def test_c3_a_named_join_status_is_still_the_build_reason() -> None:
    assert _v(_record(join_status="unjoined"), BUILD)[0] == "unjoined"
    assert _v(_record(join_status="lifecycle_missing"), BUILD)[0] == "lifecycle_missing"
    assert _v(_record(join_status="ok"), BUILD)[0] is None


# --------------------------------------------------------------------------- C5


def _cited_vault(tmp_path: Path) -> Any:
    from memfw.core.repository import Repository
    from memfw.runtime.graph import rebuild_edge_projection

    repository = Repository(tmp_path / "vault")
    repository.init()
    repository.add("m-a", "body", memory_id="m-a", privacy="public", evidence=["kh:ops/note.md"])
    repository.add(
        "m-b", "body", memory_id="m-b", privacy="public", evidence=["kh:ops/note.md#Answer"]
    )
    rebuild_edge_projection(repository)
    return repository


@pytest.mark.parametrize(
    ("legacy", "canonical"),
    [("note:ops/note.md", "kh:ops/note.md"), ("note:ops/note.md#Answer", "kh:ops/note.md#Answer")],
)
def test_c5_cited_by_canonicalizes_a_legacy_note_ref(
    tmp_path: Path, legacy: str, canonical: str
) -> None:
    from memfw.runtime.graph import memory_cited_by

    repository = _cited_vault(tmp_path)
    public = frozenset({"public"})
    got = memory_cited_by(repository, legacy, clearance=public)
    want = memory_cited_by(repository, canonical, clearance=public)
    assert got == want
    assert got["kh"] == canonical and got["memory_ids"]


def test_c5_cli_accepts_the_legacy_note_spelling(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from memfw.cli import app

    repository = _cited_vault(tmp_path)
    runner = CliRunner()
    args = ["--root", str(repository.root), "--clearance", "public"]
    legacy = runner.invoke(app, ["graph", "cited-by", "note:ops/note.md", *args])
    canonical = runner.invoke(app, ["graph", "cited-by", "kh:ops/note.md", *args])
    assert canonical.exit_code == 0, canonical.output
    assert legacy.exit_code == 0, legacy.output
    assert json.loads(legacy.output) == json.loads(canonical.output)


@pytest.mark.parametrize(
    "value",
    ["note:", "note:ops/note.md#Answer#2", "note:../x.md", "mem:m-a", "123", "kh:"],
    ids=["note-empty", "note-chunk", "note-escape", "memory", "digits", "kh-empty"],
)
def test_c5_cited_by_still_refuses_non_note_refs(tmp_path: Path, value: str) -> None:
    from memfw.runtime.graph import GraphError, memory_cited_by

    repository = _cited_vault(tmp_path)
    with pytest.raises(GraphError, match="kh_ref"):
        memory_cited_by(repository, value, clearance=frozenset({"public"}))

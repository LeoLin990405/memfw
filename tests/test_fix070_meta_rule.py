"""fix070 group M: meta-rule identity / agent / capability type checks.

meta-rule-v1.md §3.2-§3.4 (agent, capabilities), §4.1 (catalog fail-closed),
§4.2 (writeback), §4.3 (meta-feedback); memory-write-v1.md §3.1 (source_app
must not contain ``/``, ``\\``, ``..`` or NUL).  All data synthetic.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from memfw.meta.renderer import build_meta_slot_items, render_meta_doc, render_snippet
from memfw.meta.writeback import (
    CatalogCitation,
    CatalogSearchEvent,
    WritebackCandidateRequest,
    build_directory_catalog,
    build_meta_feedback_candidate,
    build_writeback_candidate,
)
from memfw.ports.meta_rule import MetaRule, MetaRuleError

NOW = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
KH_REF = "kh:vault/synthetic/alpha.md#section"
NON_STRING = [
    pytest.param(7, id="int"),
    pytest.param(["app-x"], id="list"),
    pytest.param(b"app-x", id="bytes"),
    pytest.param(True, id="bool"),
]
PATH_LIKE = [
    pytest.param("../app-a", id="dotdot"),
    pytest.param("app/a", id="slash"),
    pytest.param("app\\a", id="backslash"),
    pytest.param("app\x00a", id="nul"),
    pytest.param("app..a", id="inner-dotdot"),
]


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg-data"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg-config"))
    monkeypatch.setenv("MEMFW_VAULT", str(tmp_path / "vault"))


def _rule(rule_id: str = "fx-rule", **changes: Any) -> MetaRule:
    values: dict[str, Any] = {
        "id": rule_id,
        "scope": "base",
        "section": "routing",
        "effect": "narrow",
        "rule": "Prefer the synthetic narrow route.",
        "rationale": "Synthetic rationale.",
        "evidence": ("test:fx-synthetic",),
        "epistemic": "inference",
        "causal": "none",
        "privacy": "shared",
        "priority": 1,
    }
    values.update(changes)
    return MetaRule(**values)


def _wb(**changes: Any):
    values: dict[str, Any] = {
        "title": "Synthetic writeback",
        "body": "One reusable synthetic fact candidate.",
        "evidence": (KH_REF,),
        "source_app": "app-a",
        "source_session": "session-fx",
        "epistemic": "inference",
        "causal": "none",
        "privacy": "shared",
        "used_in_answer": True,
        "dedup_checked": True,
        "reusable": True,
    }
    values.update(changes)
    return build_writeback_candidate(WritebackCandidateRequest(**values))


def _feedback(**changes: Any):
    kwargs: dict[str, Any] = {
        "source_app": "app-a",
        "source_session": "session-fx",
        "evidence": ("test:fx-feedback",),
        "detail": "Synthetic mismatch detail.",
    }
    kwargs.update(changes)
    return build_meta_feedback_candidate("fx-rule", "synthetic mismatch", **kwargs)


# --- M1: writeback non-string identity -------------------------------------


@pytest.mark.parametrize("value", NON_STRING)
@pytest.mark.parametrize("field", ["source_app", "source_session"])
def test_writeback_non_string_identity_rejected(field: str, value: Any) -> None:
    result = _wb(**{field: value})
    assert result.accepted is False
    assert result.candidate is None
    assert result.reason == "missing_source_identity"


@pytest.mark.parametrize("value", [None, "", "  \t"])
@pytest.mark.parametrize("field", ["source_app", "source_session"])
def test_writeback_emptyish_identity_still_rejected(field: str, value: Any) -> None:
    result = _wb(**{field: value})
    assert (result.accepted, result.reason) == (False, "missing_source_identity")


def test_writeback_valid_identity_accepted_and_normalized() -> None:
    result = _wb(source_app="  App-A  ", source_session="  session-fx  ")
    assert result.accepted is True
    assert result.candidate is not None
    assert result.candidate.frontmatter["source_app"] == "app-a"
    assert result.candidate.frontmatter["source_session"] == "session-fx"


# --- M2: writeback path-like source_app ------------------------------------


@pytest.mark.parametrize("value", PATH_LIKE)
def test_writeback_path_like_source_app_rejected(value: str) -> None:
    result = _wb(source_app=value)
    assert result.accepted is False
    assert result.candidate is None
    assert result.reason == "invalid_source_app"


@pytest.mark.parametrize("value", ["app-a", "app.a", "app_a.v2", "eval-app"])
def test_writeback_dotted_but_safe_source_app_accepted(value: str) -> None:
    result = _wb(source_app=value)
    assert result.accepted is True, result.reason


def test_writeback_session_with_slash_still_accepted() -> None:
    # memory-write-v1 §3.1 restricts source_app only; source_session unchanged.
    assert _wb(source_session="sess/abc").accepted is True


# --- M3: meta-feedback non-string identity ---------------------------------


@pytest.mark.parametrize("value", NON_STRING)
@pytest.mark.parametrize("field", ["source_app", "source_session"])
def test_meta_feedback_non_string_identity_rejected(field: str, value: Any) -> None:
    with pytest.raises(MetaRuleError) as caught:
        _feedback(**{field: value})
    assert caught.value.code == "field"


def test_meta_feedback_valid_identity_accepted() -> None:
    feedback = _feedback(source_app=" App-A ", source_session=" session-fx ")
    assert feedback.frontmatter["source_app"] == "app-a"
    assert feedback.frontmatter["source_session"] == "session-fx"
    assert feedback.authority is False


# --- M4: renderer non-string agent -----------------------------------------


def _render(kind: str, agent: Any, **kw: Any):
    if kind == "snippet":
        return render_snippet([_rule()], agent=agent, now=NOW, **kw)
    if kind == "meta_doc":
        return render_meta_doc([_rule()], agent=agent, now=NOW, **kw)
    return build_meta_slot_items([_rule()], agent=agent, now=NOW, **kw)


@pytest.mark.parametrize("value", NON_STRING)
@pytest.mark.parametrize("kind", ["snippet", "meta_doc", "slot_items"])
def test_renderer_non_string_agent_rejected(kind: str, value: Any) -> None:
    with pytest.raises(MetaRuleError) as caught:
        _render(kind, value)
    assert caught.value.code == "field"


@pytest.mark.parametrize("value", [None, "", "   "])
@pytest.mark.parametrize("kind", ["snippet", "meta_doc", "slot_items"])
def test_renderer_emptyish_agent_still_rejected(kind: str, value: Any) -> None:
    with pytest.raises(MetaRuleError):
        _render(kind, value)


def test_renderer_valid_agent_in_header() -> None:
    snippet = _render("snippet", "  Kimi ", bytes_budget=2000)
    assert "agent=kimi " in snippet.text
    assert snippet.agent == "kimi"
    assert "fx-rule" in snippet.included_ids
    doc = _render("meta_doc", "kimi")
    assert doc.agent == "kimi"
    assert _render("slot_items", "kimi")


# --- M5: catalog non-string source_app / viewer_app ------------------------


def _event(**changes: Any) -> CatalogSearchEvent:
    values: dict[str, Any] = {
        "kh_ref": KH_REF,
        "query_terms": ("synthetic-shared-term",),
        "source_app": "app-a",
        "privacy": "shared",
    }
    values.update(changes)
    return CatalogSearchEvent(**values)


@pytest.mark.parametrize("value", NON_STRING)
def test_catalog_event_non_string_source_app_rejected(value: Any) -> None:
    with pytest.raises(MetaRuleError) as caught:
        _event(source_app=value)
    assert caught.value.code == "field"


@pytest.mark.parametrize("value", NON_STRING)
def test_catalog_non_string_viewer_app_rejected(value: Any) -> None:
    with pytest.raises(MetaRuleError) as caught:
        build_directory_catalog([_event()], viewer_app=value)
    assert caught.value.code == "field"


@pytest.mark.parametrize("value", NON_STRING)
def test_catalog_citation_non_string_source_app_not_visible(value: Any) -> None:
    # Session citations are gated by source_app; a non-string app must not be
    # str()-coerced into a match with the viewer.
    citation = CatalogCitation(
        kh_ref=KH_REF, source_kind="session", source_id="session-fx", source_app=value
    )
    assert citation.source_app == ""
    catalog = build_directory_catalog([], [citation], viewer_app=str(value))
    assert catalog.entries == ()
    control = CatalogCitation(
        kh_ref=KH_REF, source_kind="session", source_id="session-fx", source_app="app-a"
    )
    assert build_directory_catalog([], [control], viewer_app="app-a").entries != ()


def test_catalog_string_control_still_visible() -> None:
    catalog = build_directory_catalog([_event(source_app=" App-A ")], viewer_app="app-a")
    assert catalog.suggest_terms(KH_REF) == ("synthetic-shared-term",)


# --- M6: capabilities with non-string items --------------------------------


@pytest.mark.parametrize("value", [None, 7, ["nomcp"], b"nomcp"])
@pytest.mark.parametrize("kind", ["snippet", "meta_doc", "slot_items"])
def test_renderer_non_string_capability_rejected(kind: str, value: Any) -> None:
    with pytest.raises(MetaRuleError) as caught:
        _render(kind, "kimi", capabilities=(value,))
    assert caught.value.code == "field"


@pytest.mark.parametrize("value", ["", "   "])
def test_renderer_blank_capability_ignored(value: str) -> None:
    cap = _rule("fx-cap", scope="capability:nomcp")
    snippet = render_snippet(
        [cap, _rule()], agent="kimi", capabilities=(value,), now=NOW, bytes_budget=2000
    )
    assert "fx-cap" not in snippet.included_ids
    assert "fx-rule" in snippet.included_ids


def test_renderer_valid_capability_unlocks_rule() -> None:
    cap = _rule("fx-cap", scope="capability:nomcp")
    snippet = render_snippet(
        [cap], agent="kimi", capabilities=(" NoMCP ",), now=NOW, bytes_budget=2000
    )
    assert snippet.included_ids == ("fx-cap",)


def test_matches_agent_ignores_non_string_capabilities() -> None:
    cap = _rule("fx-cap", scope="capability:nomcp")
    assert cap.matches_agent("kimi", (None, 7, ["nomcp"])) is False
    assert cap.matches_agent("kimi", (None, "nomcp")) is True
    assert _rule(scope="agent:kimi").matches_agent(7) is False


# --- M4 (lifecycle): compute_meta_version agent ----------------------------


@pytest.mark.parametrize("value", [*NON_STRING, None, "", "   "])
def test_compute_meta_version_bad_agent_rejected(value: Any) -> None:
    from memfw.meta.lifecycle import compute_meta_version

    with pytest.raises(MetaRuleError) as caught:
        compute_meta_version("a" * 64, value)
    assert caught.value.code == "field"


def test_compute_meta_version_valid_agent_normalized_and_stable() -> None:
    from memfw.meta.lifecycle import compute_meta_version

    base = compute_meta_version("a" * 64, "kimi")
    assert len(base) == 64
    assert compute_meta_version("a" * 64, "  KIMI ") == base
    assert compute_meta_version("a" * 64, "codex") != base


# --- M4 (rulesync bypass): agent / target names must be strings -------------

RULESYNC_BAD_AGENTS = [*NON_STRING, None, "", "   "]


@pytest.mark.parametrize("value", RULESYNC_BAD_AGENTS)
def test_rulesync_resolve_agent_spec_bad_agent_rejected(value: Any) -> None:
    from memfw.meta.rulesync_bridge import list_agent_coverage_matrix, resolve_agent_spec

    with pytest.raises(MetaRuleError) as caught:
        resolve_agent_spec(value)
    assert caught.value.code == "field"
    with pytest.raises(MetaRuleError):
        list_agent_coverage_matrix([value])


@pytest.mark.parametrize("value", RULESYNC_BAD_AGENTS)
def test_rulesync_resolve_target_bad_name_rejected(value: Any) -> None:
    from memfw.meta.rulesync_bridge import resolve_rulesync_target

    with pytest.raises(MetaRuleError) as caught:
        resolve_rulesync_target(value)
    assert caught.value.code == "field"


@pytest.mark.parametrize("value", NON_STRING)
def test_rulesync_export_non_string_target_rejected(tmp_path, value: Any) -> None:
    from memfw.meta.rulesync_bridge import export_rulesync_workspace

    with pytest.raises(MetaRuleError) as caught:
        export_rulesync_workspace([_rule()], tmp_path / "export", targets=[value], now=NOW)
    assert caught.value.code == "field"


@pytest.mark.parametrize("value", NON_STRING)
def test_rulesync_compare_non_string_agent_rejected(tmp_path, value: Any) -> None:
    from memfw.meta.rulesync_bridge import compare_w1_vs_rulesync

    with pytest.raises(MetaRuleError) as caught:
        compare_w1_vs_rulesync(
            [_rule()], tmp_path / "cmp", agents=[value], execute_rulesync=False, now=NOW
        )
    assert caught.value.code == "field"


def test_rulesync_valid_string_agents_still_work(tmp_path) -> None:
    from memfw.meta.rulesync_bridge import (
        compare_w1_vs_rulesync,
        export_rulesync_workspace,
        resolve_agent_spec,
        resolve_rulesync_target,
    )

    assert resolve_agent_spec("  Kimi ").agent_id == "kimi"
    assert resolve_agent_spec("custom-x").agent_id == "custom-x"
    assert resolve_rulesync_target(" AGENTSMD ") == "agentsmd"
    result = export_rulesync_workspace(
        [_rule()], tmp_path / "export", targets=[" Kimi ", "agentsmd"], now=NOW
    )
    assert result.requested_agents == ("kimi", "agentsmd")
    report = compare_w1_vs_rulesync(
        [_rule()], tmp_path / "cmp", agents=[" Kimi "], execute_rulesync=False, now=NOW
    )
    assert report is not None


# --- M6 (container): capabilities must be list/tuple/set/frozenset or None ----


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(5, id="int"),
        pytest.param("search", id="str"),
        pytest.param(b"search", id="bytes"),
        pytest.param({"search": True}, id="dict"),
    ],
)
@pytest.mark.parametrize("kind", ["snippet", "meta_doc", "slot_items"])
def test_renderer_capabilities_bad_container_rejected(kind: str, value: Any) -> None:
    with pytest.raises(MetaRuleError) as caught:
        _render(kind, "kimi", capabilities=value)
    assert caught.value.code == "field"


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(["NoMCP"], id="list"),
        pytest.param((" nomcp ",), id="tuple"),
        pytest.param({"nomcp"}, id="set"),
        pytest.param(frozenset({"nomcp"}), id="frozenset"),
    ],
)
def test_renderer_capabilities_valid_containers_unlock(value: Any) -> None:
    cap = _rule("fx-cap", scope="capability:nomcp")
    snippet = render_snippet([cap], agent="kimi", capabilities=value, now=NOW, bytes_budget=2000)
    assert snippet.included_ids == ("fx-cap",)


def test_renderer_capabilities_none_is_empty() -> None:
    cap = _rule("fx-cap", scope="capability:nomcp")
    snippet = render_snippet(
        [cap, _rule()], agent="kimi", capabilities=None, now=NOW, bytes_budget=2000
    )
    assert snippet.included_ids == ("fx-rule",)

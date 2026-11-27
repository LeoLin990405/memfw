"""Superseded acceptance cases of the 0.8.0 suite (Leo 2026-11-25).

The old MX3 test files stay byte-identical: this registry is the only place
that says which of their cases no longer count.  ``conftest.py`` reads it at
collection time and adds ``pytest.mark.skip(reason=...)`` to each listed case.
No test is deleted and no assertion is changed.

Keys are ``<file name>::<test function name>``.  A parametrised function is
listed once and covers all of its parameter sets.

Source of the decisions: the rulings sheet ``rulings-070-080-20261125`` --
MX18-1 (fingerprint) and MX18-2 (rerank defaults), both approved by Leo on
2026-11-25 ("all as recommended").
"""

from __future__ import annotations

_FP = (
    "superseded by embedder-fingerprint-v1 §1 "
    "(qdrant-recall-v1 {where} is marked superseded), Leo 2026-11-25 MX18-1"
)
_RR = (
    "superseded by rerank-http-v1 {where}, Leo 2026-11-25 MX18-2; "
    "the new behaviour is covered by tests/acceptance/rerank_default/{cover}"
)

SUPERSEDED: dict[str, str] = {
    # -- MX3 fingerprint suite: 15 cases (qdrant adapter entry points) -------
    # qdrant-recall-v1 §5.2: unified_embedder_fingerprint /
    # check_embedder_fingerprint on memfw_adapter_qdrant.embed.
    "test_embedder_fingerprint.py::test_qdrant_unified_fingerprint_is_the_formula_the_contract_writes":
        _FP.format(where="§5.2"),
    "test_embedder_fingerprint.py::test_qdrant_unified_fingerprint_takes_the_documented_keyword_names":
        _FP.format(where="§5.2"),
    "test_embedder_fingerprint.py::test_the_two_packages_compute_the_same_fingerprint":
        _FP.format(where="§5.2"),
    "test_embedder_fingerprint.py::test_qdrant_check_embedder_fingerprint_returns_none_for_equal_fingerprints":
        _FP.format(where="§5.2"),
    "test_embedder_fingerprint.py::test_qdrant_check_embedder_fingerprint_returns_mismatch_when_they_differ":
        _FP.format(where="§5.2"),
    # three parameter sets
    "test_embedder_fingerprint.py::test_qdrant_check_embedder_fingerprint_treats_an_empty_side_as_a_mismatch":
        _FP.format(where="§5.2"),
    # qdrant-recall-v1 §2 table rows 1-3: Settings fields.
    "test_embedder_fingerprint.py::test_settings_verify_embedder_fingerprint_defaults_to_false":
        _FP.format(where="§2 table row verify_embedder_fingerprint"),
    "test_embedder_fingerprint.py::test_settings_expected_embedder_fingerprint_defaults_to_empty":
        _FP.format(where="§2 table row expected_embedder_fingerprint"),
    "test_embedder_fingerprint.py::test_settings_embedder_version_defaults_to_empty":
        _FP.format(where="§2 table row embedder_version"),
    # qdrant-recall-v1 §2 table row 4 + §5.2: EnvEmbedder(model_version).
    # The observed None is getattr's default in the test, not a product value.
    "test_embedder_fingerprint.py::test_the_embedder_version_is_empty_when_the_env_var_is_unset":
        _FP.format(where="§2 table row model_version / §5.2"),
    "test_embedder_fingerprint.py::test_an_empty_model_version_and_an_absent_one_hash_the_same":
        _FP.format(where="§2 table row model_version / §5.2"),
    "test_embedder_fingerprint.py::test_a_non_empty_model_version_changes_the_embedder_fingerprint":
        _FP.format(where="§2 table row model_version / §5.2"),
    "test_embedder_fingerprint.py::test_the_default_embedder_fingerprint_is_one_of_the_two_known_formulas":
        _FP.format(where="§5.2"),
    # -- MX3 rerank suite: 3 cases (old TEI / legacy-jina defaults) ----------
    "test_rerank_http.py::test_the_legacy_constructor_defaults_to_the_jina_wire_format":
        _RR.format(
            where="§1.3-§1.4 (explicit None == not given -> llama.cpp/jina)",
            cover="test_rerank_default_scenarios.py::test_s1_library_default_is_jina_at_the_configured_v1_rerank",
        ),
    "test_rerank_http.py::test_the_cli_does_not_rely_on_the_legacy_jina_default":
        _RR.format(
            where="§1.3 (default backend llama.cpp, wire format jina)",
            cover="test_rerank_default_scenarios.py::test_s1_cli_default_is_jina_at_the_configured_v1_rerank",
        ),
    "test_rerank_http.py::test_the_cli_sends_a_tei_body_by_default":
        _RR.format(
            where="§1.3 (default backend llama.cpp, wire format jina)",
            cover="test_rerank_default_scenarios.py::test_s1_cli_default_is_jina_at_the_configured_v1_rerank",
        ),
}

#: Known baseline-only errors that are registered but NOT skipped (they pass
#: on the dev tip).  Kept here so the registry is the single list of old-suite
#: gaps; see the report of test080/oldsuites for the classification.
KNOWN_BASELINE_ERRORS: dict[str, str] = {
    "test_scoring_gaps.py": (
        "14 setup errors on release/0.6.0-r2 07b0a323 only (feature absent on "
        "the baseline); 0 errors on the dev tip. Registered, not skipped, "
        "Leo 2026-11-25 MX18-8"
    ),
}


def reason_for(file_name: str, function_name: str) -> str | None:
    """The skip reason for one collected case, or ``None``."""
    return SUPERSEDED.get(f"{file_name}::{function_name}")

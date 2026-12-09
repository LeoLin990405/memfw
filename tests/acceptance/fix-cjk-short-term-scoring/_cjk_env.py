# ruff: noqa: E501
"""Environment names and helpers for the fix-cjk-short-term-scoring suite.

Everything here is derived from the normative documents only:

* specs/notes-fts-cjk-ranking/spec.md (setting name, values, environment
  variable, error wording);
* design.md "开发交付后裁定" / "同源审计 #1 裁定" / "r2 交付裁定";
* docs/cjk-short-term-scoring.md (the section cap and its environment
  variable, the two skipped codes).

No source file of the product is read.
"""

from __future__ import annotations

import contextlib
import os
from collections.abc import Iterator
from pathlib import Path

#: The setting's environment variable (spec: "环境变量覆盖 vault.yaml").
SETTING_ENV = "MEMFW_SEARCH_CJK_SHORT_SCORING"

#: The section cap's environment variable (docs; r2 ruling, Minor 1).
MAX_SECTIONS_ENV = "MEMFW_SEARCH_CJK_SHORT_SCORING_MAX_SECTIONS"

#: Native MCP clearance switch used by the product's own server process.
CLEARANCE_ENV = "MEMFW_MCP_CLEARANCE"

#: Fleet compatibility layer switch.
FLEET_COMPAT_ENV = "MEMFW_MCP_FLEET_COMPAT"

#: The setting key as it appears in vault.yaml and in the error message.
SETTING_KEY = "search.fts.cjk_short_scoring"

#: The cap key as it appears in vault.yaml.
MAX_SECTIONS_KEY = "search.fts.cjk_short_scoring_max_sections"

#: The two allowed values (spec: quoted strings "off" or "bm25").
ALLOWED_VALUES = ("off", "bm25")

#: The wording the spec demands for a configuration error.
ERROR_TEXT = "search.fts.cjk_short_scoring must be 'off' or 'bm25'"

#: The fixed codes the design and the docs name.
CODE_FAILED = "cjk_short_scoring_failed"
CODE_SKIPPED_ADMISSION = "cjk_short_scoring_skipped:admission"
CODE_SKIPPED_SIZE = "cjk_short_scoring_skipped:size"

#: The catalog the visibility rule may read (docs/cjk-short-term-scoring.md:
#: "the catalog the visibility rule may read (MEMFW_CATALOG_ADMIT_HYBRID,
#: MEMFW_CATALOG_DB and its -wal file)").
CATALOG_HYBRID_ENV = "MEMFW_CATALOG_ADMIT_HYBRID"
CATALOG_DB_ENV = "MEMFW_CATALOG_DB"

#: The markers of an unfinished repository transaction (docs/evaluation.md:
#: "a snapshot with an interrupted write (.pending.json,
#: .event-append.pending.json: reading it would need memfw recover)").
PENDING_MARKERS: tuple[str, ...] = (".pending.json", ".event-append.pending.json")

#: The wording the spec demands when `search` / `search.fts` is not a mapping
#: ("错误信息以 vault.yaml search and search.fts must be mappings 开头").
MAPPING_ERROR_PREFIX = "vault.yaml search and search.fts must be mappings"

#: Proxy variables are removed for every test and every child process.
PROXY_VARS = (
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)

#: Runner-internal variables that must survive the per-test cleanup.
KEEP_VARS = frozenset(
    {
        "MEMFW_BIN",
        "MEMFW_VENV",
        "MEMFW_SUITE_TARGET",
        "MEMFW_GIT_DIR",
        # Where test_perf_record.py writes its latency record (never a product
        # variable; the runner passes it through).
        "MEMFW_PERF_RECORD",
        # The same for the 4k-section latency gate (test_latency_gate.py).
        "MEMFW_LATENCY_GATE_RECORD",
        # Where test_sessions_meta.py appends its measured ingest seconds (never
        # a product variable; the runner passes it through).
        "MEMFW_SESSIONS_META_RECORD",
        # Where test_catalog_path_forms.py appends its per-cell degradation
        # pattern (never a product variable; the runner passes it through).
        "MEMFW_FORMS_RECORD",
        # Where test_admission_cache.py appends the per-call pattern of its two
        # loud-degradation cells (r5b; never a product variable).
        "MEMFW_ADMCACHE_RECORD",
        # Applies the baseline strict-xfail marks (see _cjk_baseline.py).
        "MEMFW_BASELINE_XFAIL",
        # MEMFW_CJK_GOLDEN_STRICT=1: a missing golden environment fails instead
        # of skipping (_cjk_matrix.arms_for_this_env; never a product variable).
        "MEMFW_CJK_GOLDEN_STRICT",
    }
)


def scrub_environment(environ: dict[str, str]) -> dict[str, str]:
    """A copy of environ without proxy or product variables."""
    out = {}
    for key, value in environ.items():
        if key in PROXY_VARS:
            continue
        if key.startswith("MEMFW_") and key not in KEEP_VARS:
            continue
        out[key] = value
    return out


def fake_home(root: Path) -> dict[str, str]:
    """Create an isolated HOME/XDG triple under root and return the vars."""
    home = root / "home"
    (home / ".local" / "share").mkdir(parents=True, exist_ok=True)
    (home / ".config").mkdir(parents=True, exist_ok=True)
    (home / ".cache").mkdir(parents=True, exist_ok=True)
    return {
        "HOME": str(home),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
    }


def child_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    """Environment for a child process: scrubbed, plus extra."""
    env = scrub_environment(dict(os.environ))
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if extra:
        env.update(extra)
    return env


@contextlib.contextmanager
def setting_env(**values: str | None) -> Iterator[None]:
    """Temporarily set (str) or remove (None) environment variables."""
    saved = {key: os.environ.get(key) for key in values}
    try:
        for key, value in values.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value

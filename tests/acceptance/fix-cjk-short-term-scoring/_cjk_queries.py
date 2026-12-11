# ruff: noqa: E501
"""Query sets for the fix-cjk-short-term-scoring acceptance suite.

All queries are invented.  `GOLDEN_QUERIES` and the spec query live in
`_cjk_vault.py` next to the vaults they were written for.
"""

from __future__ import annotations

#: English / ASCII queries the spec's "英文查询在 bm25 下不变" scenario names:
#: a 2-character ASCII word, accented letters, AND/OR/NOT, a prefix, a quoted
#: phrase and punctuation.
ENGLISH_QUERIES: tuple[str, ...] = (
    "AI",
    "AI scheduler",
    "café notes",
    "Moss OR Cinder",
    "Moss NOT Ladder",
    "scheduler AND backup",
    "fila*",
    '"Moss Ladder"',
    "scheduler?",
    "  scheduler  ",
    "SCHEDULER",
    "backup, scheduler; notes!",
    "harbor lantern",
)

#: Queries that must return at least one hit on the golden vault, so an
#: "unchanged" comparison is never comparing two empty answers.
ENGLISH_QUERIES_WITH_HITS: tuple[str, ...] = (
    "AI",
    "AI scheduler",
    "café notes",
    "Moss OR Cinder",
    "scheduler AND backup",
    "fila*",
    '"Moss Ladder"',
    "scheduler?",
    "SCHEDULER",
    "harbor lantern",
)

#: Queries whose jieba cut holds no CJK short term at all, so they never take the
#: joint path.  Every entry was **measured** on the golden vault: the joint
#: candidate statement is not executed and the query returns hits.  The premise
#: is pinned by `test_long_cjk_queries_do_not_take_the_joint_path`, so a later
#: edit cannot quietly put a short-term query back in.
#: "数据库 AI" carries a short term that is not CJK -- the other half of the
#: spec's condition ("查询的短词里不含 CJK 字符的").
#: (An earlier set used 知识图谱 / 容灾演练 / 增量同步 / 调度器, which jieba cuts
#: into 2-character words: those queries DO take the joint path.)
LONG_CJK_QUERIES: tuple[str, ...] = (
    "人工智能 数据库",
    "人工智能",
    "数据库",
    "人工智能 scheduler",
    "数据库 AI",
    "人工智能 数据库 scheduler",
)

#: Queries whose short terms do contain CJK characters (the joint path).
CJK_SHORT_QUERIES: tuple[str, ...] = (
    "备份迁移 scheduler",
    "备份",
    "迁移 scheduler",
    "备份 迁移",
    "容灾 备份 scheduler",
)

#: Pairs of queries that differ only in the ASCII case of their English words.
#: The joint scoring compares ASCII-case-insensitively (design 2.2: 「比较时
#: ASCII 小写化（与 ``short_terms_clause`` 的 ``lower()`` 口径一致）」), so both
#: spellings must rank identically.  The candidate set is already
#: case-insensitive, so only a case-sensitive *scoring* breaks these pairs.
CASE_VARIANT_QUERY_PAIRS: tuple[tuple[str, str], ...] = (
    ("备份 SCHEDULER", "备份 scheduler"),
    ("备份迁移 SCHEDULER", "备份迁移 scheduler"),
    ("迁移 BACKUP", "迁移 backup"),
    ("备份 AI", "备份 ai"),
)

#: A query written as one double-quoted phrase (the original path, spec 2.1).
#: The two 2-character CJK phrases are the only shape that can reach the
#: quoted-phrase gate: a phrase of three or more characters is a single long
#: term, so it never produces a short term at all (see README §5.1).
QUOTED_PHRASE_QUERIES: tuple[str, ...] = (
    '"备份"',
    '"迁移"',
    '"备份迁移"',
    '"Moss Ladder"',
    '"scheduler backup"',
)

#: Quoted phrases that must return at least one hit, so an "unchanged"
#: comparison is never comparing two empty answers.
QUOTED_PHRASE_QUERIES_WITH_HITS: tuple[str, ...] = (
    '"备份"',
    '"迁移"',
    '"Moss Ladder"',
    '"scheduler backup"',
)

#: The phrase-semantics control: no golden memory contains these four
#: characters contiguously, so the quoted form matches nothing while the same
#: characters unquoted match by short-term substring.  A product that turned a
#: quoted phrase into a joint / OR query would answer the quoted form with hits.
QUOTED_PHRASE_CONTROL: str = '"备份迁移"'
QUOTED_PHRASE_CONTROL_UNQUOTED: str = "备份迁移"

#: The 14 non-CJK parity queries of this suite.  The 0.8.1 release audit's own
#: 14-query parity suite and its serialised golden (SHA-256 53c251ec...a79e3)
#: are **not** part of this repository, so this suite records its own set; see
#: README "未决问题" and the report's QUESTION.
NON_CJK_PARITY_QUERIES: tuple[str, ...] = (
    "scheduler",
    "backup",
    "notes",
    "AI",
    "filaments",
    "Moss Ladder",
    "Cinder Aisle",
    "harbor lantern",
    "café",
    "scheduler AND backup",
    "Moss OR Cinder",
    "Moss NOT Ladder",
    "fila*",
    '"Moss Ladder"',
)

# ruff: noqa: E501  (fixture data and spec quotes are kept on one line)
"""Query sets and the made-up CJK index used by the "off" and CJK tests.

All strings are invented or come from the public synthetic bank.  The golden
results for them are recorded in ``_relaxfts_fixture_golden.py``.
"""

from __future__ import annotations

import re

from _relaxfts_fixture_bank import DEV_QUESTIONS

_TOKEN = re.compile(r"\w+", re.UNICODE)


def quoted_and_tokens(text: str) -> str:
    """Every word token double-quoted and joined by a space (implicit AND).

    This is the eval tool's *legacy* query shape as the eval-tool spec
    describes it ("quoting every token and joining them with an implicit AND").
    It is used here only to give the "off" comparison more matching queries.
    """
    return " ".join(f'"{token}"' for token in _TOKEN.findall(text))


#: Every syntax form FTS5 documents, plus punctuation the 0.6.0 fix handles.
#: (Checklist 6.2: an "unchanged" claim must cover all documented forms.)
SYNTAX_QUERIES: tuple[str, ...] = (
    "Moss Ladder filaments",
    "filaments",
    "zeppelin",
    "zeppelin quasar",
    '"Moss Ladder"',
    '"Ladder Moss"',
    "Moss OR Cinder",
    "Moss NOT Ladder",
    "Moss AND filaments",
    "fila*",
    "body:Moss",
    "NEAR(Moss filaments, 3)",
    "(Moss OR Cinder) filaments",
    "How many filaments does the river sketch use?",
    "How many filaments does Moss Ladder use",
    '"unbalanced quote',
    "colon: Moss",
    "Moss？",
    "!!!",
    "moss-ladder",
    "Moss's filaments",
    "  Moss   Ladder  ",
    "MOSS ladder",
)


def off_queries() -> tuple[tuple[str, str], ...]:
    """``(label, query)`` pairs for the byte-identical "off" comparison.

    For each of the 105 public dev questions: the raw question, its quoted
    token form, and its capitalised words after the first (the names in the
    question, so that many "off" queries actually match rows); then every
    syntax form above.
    """
    pairs: list[tuple[str, str]] = []
    for qid, _category, text in DEV_QUESTIONS:
        pairs.append((f"{qid}:raw", text))
        pairs.append((f"{qid}:quoted", quoted_and_tokens(text)))
        names = [t for t in _TOKEN.findall(text)[1:] if t[:1].isupper()]
        if names:
            pairs.append((f"{qid}:names", " ".join(names)))
    for index, text in enumerate(SYNTAX_QUERIES):
        pairs.append((f"syntax-{index:02d}", text))
    return tuple(pairs)


#: A made-up CJK index.  No real titles.
CJK_DOCUMENTS: tuple[tuple[str, str], ...] = (
    ("cjk_ladder", "苔藓梯子使用四根灯丝"),
    ("cjk_river", "河流素描在晚上完成"),
    ("cjk_harbor", "港口笔记记录了三个抽屉"),
    ("cjk_mixed", "灯丝 filament 混合文本"),
    ("cjk_only_ladder", "梯子靠在墙上"),
)

CJK_QUERIES: tuple[str, ...] = (
    "苔藓梯子",
    "灯丝数量是多少",
    "河流 素描",
    "港口笔记有几个抽屉？",
    "灯丝 filament",
    "梯子 抽屉",
    "完全无关的词语",
    "苔藓",
)

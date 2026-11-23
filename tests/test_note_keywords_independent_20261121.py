"""Independent black-box acceptance tests for memfw.retrieval.note_keywords.prepare_note_query.

Covers requirements K1-K6 from Gemini rev 4 without inspecting src/ implementation code.
"""

from __future__ import annotations

import json
import random
import subprocess
import sys

import pytest

from memfw.retrieval.note_keywords import MAX_KEYWORDS, PreparedQuery, prepare_note_query

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

FILLER_WORDS: frozenset[str] = frozenset(
    {
        "那门",
        "那篇",
        "这个",
        "这些",
        "哪些",
        "哪个",
        "怎么",
        "什么",
        "为什么",
        "到底",
        "可以",
        "还是",
        "以及",
        "因为",
        "所以",
        "但是",
        "如果",
        "一下",
        "时候",
        "里面",
    }
)


def _cjk_count(text: str) -> int:
    return sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")


def _strip_whitespace(text: str) -> str:
    return "".join(text.split())


def _term_intact(res: PreparedQuery, term: str) -> bool:
    return (term in res.keywords) or (term in res.search_text)


# ---------------------------------------------------------------------------
# K1: Multi-char domain terms must stay intact (never shattered into fragments)
# ---------------------------------------------------------------------------

K1_REQUIRED_TERMS = [
    pytest.param(
        "我在机器学习课笔记里记过梯度下降和牛顿法在非凸函数上的收敛差异吗？",
        "梯度下降",
        ("梯度", "下降"),
        id="k1-gradient-descent-mid",
    ),
    pytest.param(
        "优化算法复习提纲里怎么推导梯度下降？",
        "梯度下降",
        ("梯度", "下降"),
        id="k1-gradient-descent-end",
    ),
    pytest.param(
        "深度学习笔记里关于随机梯度下降的方差缩减和动量项推导放在哪一页？",
        "随机梯度下降",
        ("随机", "梯度", "下降"),
        id="k1-sgd",
    ),
    pytest.param(
        "微调大语言模型时余弦退火调整学习率的实验记录写在哪里了？",
        "学习率",
        ("学习", "率"),
        id="k1-learning-rate",
    ),
    pytest.param(
        "自然语言处理课程里整理的多语言平行语料库清洗流程笔记在哪？",
        "语料库",
        ("语料", "库"),
        id="k1-corpus",
    ),
    pytest.param(
        "分布式存储项目的系统架构评审纪要和容灾方案放在哪个目录？",
        "系统架构",
        ("系统", "架构"),
        id="k1-system-architecture",
    ),
]

K1_EXTRA_DOMAIN_TERMS = [
    pytest.param(
        "神经网络入门笔记里关于反向传播和计算图求导的步骤记在哪里？",
        "反向传播",
        ("反向", "传播"),
        id="k1-backprop",
    ),
    pytest.param(
        "Transformer 精读笔记里多头注意力机制的矩阵维度推导写在哪份文档？",
        "注意力机制",
        ("注意力", "机制"),
        id="k1-attention-mechanism",
    ),
    pytest.param(
        "论文调研笔记里对比知识图谱和向量检索在多跳问答上的实验结论是什么？",
        "知识图谱",
        ("知识", "图谱"),
        id="k1-knowledge-graph",
    ),
    pytest.param(
        "脚本工具笔记里关于正则表达式回溯灾难的排查记录放在哪个文件？",
        "正则表达式",
        ("正则", "表达式"),
        id="k1-regex",
    ),
    pytest.param(
        "计算机视觉复习笔记里卷积神经网络感受野计算公式的例子在哪个目录？",
        "卷积神经网络",
        ("卷积", "神经网络"),
        id="k1-cnn",
    ),
    pytest.param(
        "后端部署手册里关于四层负载均衡和健康检查超时的配置记录在哪？",
        "负载均衡",
        ("负载", "均衡"),
        id="k1-load-balancing",
    ),
]


@pytest.mark.parametrize(("question", "term", "fragments"), K1_REQUIRED_TERMS)
def test_k1_required_domain_terms_intact(
    question: str,
    term: str,
    fragments: tuple[str, ...],
) -> None:
    """K1: Core required multi-char terms appear intact in keywords or search_text."""
    res = prepare_note_query(question)
    assert isinstance(res, PreparedQuery)
    found_frags = [f for f in fragments if f in res.keywords]
    assert _term_intact(res, term), (
        f"Expected intact term {term!r} in keywords or search_text; "
        f"got keywords={res.keywords!r}, search_text={res.search_text!r}, "
        f"rewritten={res.rewritten!r}, fragments_present={found_frags!r}"
    )


@pytest.mark.parametrize(("question", "term", "fragments"), K1_EXTRA_DOMAIN_TERMS)
def test_k1_additional_domain_terms_intact(
    question: str,
    term: str,
    fragments: tuple[str, ...],
) -> None:
    """K1: Additional multi-char domain terms beyond prompt examples stay intact."""
    res = prepare_note_query(question)
    assert isinstance(res, PreparedQuery)
    found_frags = [f for f in fragments if f in res.keywords]
    assert _term_intact(res, term), (
        f"Expected intact term {term!r} in keywords or search_text; "
        f"got keywords={res.keywords!r}, search_text={res.search_text!r}, "
        f"rewritten={res.rewritten!r}, fragments_present={found_frags!r}"
    )


@pytest.mark.parametrize(
    ("template", "term"),
    [
        ("{term}在工程实践里常见的坑有哪些？", "系统架构"),
        ("笔记里记录的{term}和基线对比结果在哪里？", "随机梯度下降"),
        ("请问关于{term}的调优经验记在哪个文件？", "梯度下降"),
        ("复习资料里怎么解释{term}？", "梯度下降"),
        ("项目文档提到{term}直到上线前才定稿吗？", "系统架构"),
    ],
)
def test_k1_domain_terms_across_sentence_positions(template: str, term: str) -> None:
    """K1: Multi-char terms stay intact at start, middle, and end of questions."""
    question = template.format(term=term)
    res = prepare_note_query(question)
    assert _term_intact(res, term), (
        f"Term {term!r} lost in question {question!r}; "
        f"got keywords={res.keywords!r}, search_text={res.search_text!r}"
    )


# ---------------------------------------------------------------------------
# K2: Long sentences (>= 40 Chinese chars), 5 keyword slots
# ---------------------------------------------------------------------------

K2_LONG_SENTENCES = [
    pytest.param(
        "course",
        (
            "我在翻找那门机器学习课的复习记录时，想不起来关于梯度下降和拟牛顿法"
            "在《统计学习方法》/CS229 讲义里有哪些区别，这个地方当时是怎么推导的？"
        ),
        {"梯度下降", "拟牛顿法", "统计学习方法", "CS229", "机器学习"},
        ("梯度下降", "CS229"),
        id="k2-course-ml-optimization",
    ),
    pytest.param(
        "course",
        (
            "那门现代文学与电影赏析课上，老师对比过科幻小说和黑色电影的叙事节奏，"
            "我在《银翼杀手》/《神经漫游者》的听课记录里写了哪些分析，这个主题怎么展开？"
        ),
        {"科幻小说", "黑色电影", "银翼杀手", "神经漫游者", "现代文学", "电影赏析", "叙事节奏"},
        ("科幻小说", "银翼杀手"),
        id="k2-course-literature-film",
    ),
    pytest.param(
        "project",
        (
            "我们上次评审这个后端项目的系统架构时，对比过 SQLite/FTS5 和向量检索的查询延迟，"
            "到底在设计文档里记了哪些折中方案，线上超时之后该怎么回退？"
        ),
        {"系统架构", "SQLite", "FTS5", "向量检索", "查询延迟", "折中方案", "设计文档"},
        ("SQLite", "FTS5"),
        id="k2-project-architecture-search",
    ),
    pytest.param(
        "project",
        (
            "排查这个网关服务线上故障的时候，我记得在《运维手册》/Grafana 告警记录里"
            "写过熔断降级和内存泄漏的关联，但是现在忘了当时列了哪些排查步骤，怎么复现的？"
        ),
        {"Grafana", "熔断降级", "内存泄漏", "运维手册", "网关服务", "告警记录"},
        ("Grafana", "内存泄漏"),
        id="k2-project-gateway-observability",
    ),
    pytest.param(
        "research",
        (
            "我之前整理《Attention》/RoPE 论文精读笔记的时候，对比过位置编码和注意力机制"
            "在长上下文里的表现，现在想查查这个部分到底记了哪些实验结论，怎么复现？"
        ),
        {"Attention", "RoPE", "位置编码", "注意力机制", "长上下文", "实验结论"},
        ("Attention", "RoPE"),
        id="k2-research-positional-encoding",
    ),
    pytest.param(
        "research",
        (
            "关于多语言语料库清洗的那篇研究笔记，我记得里面对比了困惑度过滤和语义去重"
            "在《FineWeb》/Dolma 上的效果，这个基准到底是怎么测的，还有哪些局限？"
        ),
        {"语料库", "困惑度", "语义去重", "FineWeb", "Dolma", "多语言", "研究笔记"},
        ("FineWeb", "Dolma"),
        id="k2-research-corpus-pipeline",
    ),
]


@pytest.mark.parametrize(
    ("style", "question", "high_info_pool", "anchor_terms"),
    K2_LONG_SENTENCES,
)
def test_k2_long_sentence_slot_cap_and_no_fillers(
    style: str,
    question: str,
    high_info_pool: set[str],
    anchor_terms: tuple[str, ...],
) -> None:
    """K2: Long sentences (>=40 CJK chars) compress to <=5 slots without filler words."""
    assert _cjk_count(question) >= 40, f"Test fixture must have >= 40 CJK chars: {style}"

    res = prepare_note_query(question)
    assert res.rewritten is True, (
        f"[{style}] Long sentence should be compressed, got rewritten=False "
        f"(search_text={res.search_text!r})"
    )
    assert 1 <= len(res.keywords) <= MAX_KEYWORDS == 5, (
        f"[{style}] Expected 1..5 keywords, got {len(res.keywords)}: {res.keywords!r}"
    )

    fillers_hit = [kw for kw in res.keywords if kw in FILLER_WORDS]
    assert not fillers_hit, (
        f"[{style}] Filler/function words took keyword slots: {fillers_hit!r} "
        f"in {res.keywords!r}"
    )


@pytest.mark.parametrize(
    ("style", "question", "high_info_pool", "anchor_terms"),
    K2_LONG_SENTENCES,
)
def test_k2_long_sentence_keeps_high_information_terms(
    style: str,
    question: str,
    high_info_pool: set[str],
    anchor_terms: tuple[str, ...],
) -> None:
    """K2: Highest-information multi-char concepts and anchors win the 5 keyword slots."""
    assert _cjk_count(question) >= 40

    res = prepare_note_query(question)
    matched_high_info = [
        term for term in high_info_pool if any(term in kw for kw in res.keywords)
    ]
    assert len(matched_high_info) >= 3, (
        f"[{style}] Expected >=3 high-information concepts in top-5 slots; "
        f"matched={matched_high_info!r}, keywords={res.keywords!r}"
    )

    missing_anchors = [a for a in anchor_terms if not _term_intact(res, a)]
    assert not missing_anchors, (
        f"[{style}] Missing anchor concepts {missing_anchors!r}; "
        f"got keywords={res.keywords!r}, search_text={res.search_text!r}"
    )


# ---------------------------------------------------------------------------
# K3: Short queries preserved (keep key term, never glue space-separated words)
# ---------------------------------------------------------------------------


def test_k3_short_question_keeps_learning_rate() -> None:
    """K3: '学习率怎么调' must preserve '学习率' in keywords."""
    res = prepare_note_query("学习率怎么调")
    assert "学习率" in res.keywords, (
        f"Expected '学习率' in keywords, got keywords={res.keywords!r}, "
        f"search_text={res.search_text!r}"
    )
    assert "怎么" not in res.keywords, f"Filler '怎么' should not be kept: {res.keywords!r}"


@pytest.mark.parametrize(
    ("question", "expected_term"),
    [
        ("语料库怎么清洗", "语料库"),
        ("梯度下降是什么", "梯度下降"),
        ("系统架构怎么画", "系统架构"),
    ],
)
def test_k3_other_short_questions_preserve_domain_term(
    question: str,
    expected_term: str,
) -> None:
    """K3: Short Chinese questions preserve their core multi-char term."""
    res = prepare_note_query(question)
    assert _term_intact(res, expected_term), (
        f"Expected {expected_term!r} preserved for short query {question!r}; "
        f"got keywords={res.keywords!r}, search_text={res.search_text!r}"
    )


def test_k3_space_separated_two_words_never_glued() -> None:
    """K3: '笔记 索引' (two separate words) must NOT be glued into one token."""
    res = prepare_note_query("笔记 索引")
    assert "笔记索引" not in res.keywords, f"Words were glued: {res.keywords!r}"
    assert "笔记索引" not in res.search_text, (
        f"Words were glued in search_text: {res.search_text!r}"
    )
    assert res.keywords == ("笔记", "索引"), f"Expected ('笔记', '索引'), got {res.keywords!r}"
    assert res.rewritten is False, f"Short 2-word query should not be rewritten: {res!r}"


@pytest.mark.parametrize(
    ("query", "expected_tokens", "forbidden_glued"),
    [
        ("梯度 下降", ("梯度", "下降"), "梯度下降"),
        ("学习率 调度 曲线", ("学习率", "调度", "曲线"), "学习率调度"),
        ("fleet_memory QMD INDEX.md", ("fleet_memory", "QMD", "INDEX.md"), "fleet_memoryQMD"),
    ],
)
def test_k3_other_space_separated_short_queries_not_glued(
    query: str,
    expected_tokens: tuple[str, ...],
    forbidden_glued: str,
) -> None:
    """K3: Whitespace-separated short queries remain separate tokens without gluing."""
    res = prepare_note_query(query)
    assert forbidden_glued not in res.keywords
    assert forbidden_glued not in res.search_text
    assert res.keywords == expected_tokens
    assert res.rewritten is False


# ---------------------------------------------------------------------------
# K4: No-jieba fallback (does not crash, marks segmenter missing)
# ---------------------------------------------------------------------------

_NO_JIEBA_HARNESS = """
import json
import sys
from importlib.abc import MetaPathFinder

class _BlockJieba(MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname == "jieba" or fullname.startswith("jieba."):
            raise ModuleNotFoundError(f"Blocked in K4 test: {fullname}")
        return None

sys.meta_path.insert(0, _BlockJieba())
for mod_name in list(sys.modules):
    if mod_name == "jieba" or mod_name.startswith("jieba."):
        del sys.modules[mod_name]

from memfw.retrieval.note_keywords import prepare_note_query

queries = json.loads(sys.argv[1])
out = []
for q in queries:
    res = prepare_note_query(q)
    out.append({
        "query": q,
        "search_text": res.search_text,
        "keywords": list(res.keywords),
        "rewritten": res.rewritten,
        "segmenter": res.segmenter,
    })
print(json.dumps(out, ensure_ascii=False))
"""


def _run_without_jieba(queries: list[str]) -> list[dict[str, object]]:
    proc = subprocess.run(
        [sys.executable, "-c", _NO_JIEBA_HARNESS, json.dumps(queries, ensure_ascii=False)],
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
    )
    assert proc.returncode == 0, (
        f"prepare_note_query crashed without jieba (rc={proc.returncode})\n"
        f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )
    return json.loads(proc.stdout)


def test_k4_no_jieba_spaceless_chinese_does_not_crash_and_marks_missing() -> None:
    """K4: Missing jieba does not crash on Chinese queries and sets segmenter='missing'."""
    queries = [
        "学习率怎么调",
        "我在机器学习课笔记里记过梯度下降和随机梯度下降的收敛对比吗？",
        (
            "那门机器学习课讲到梯度下降和拟牛顿法在《统计学习方法》/CS229 讲义里"
            "有哪些区别，这个地方当时是怎么推导的？"
        ),
    ]
    results = _run_without_jieba(queries)
    assert len(results) == len(queries)

    for item in results:
        assert item["segmenter"] == "missing", (
            f"Expected segmenter='missing' without jieba for {item['query']!r}, got {item!r}"
        )
        assert isinstance(item["search_text"], str) and item["search_text"].strip(), (
            f"Expected non-empty fallback search_text, got {item!r}"
        )
        assert item["rewritten"] is False, (
            f"Expected unrewritten fallback without jieba for spaceless Chinese, got {item!r}"
        )


def test_k4_no_jieba_space_separated_and_ascii_do_not_crash() -> None:
    """K4: Missing jieba also does not crash on short space-separated or ASCII queries."""
    queries = [
        "笔记 索引",
        "SQLite FTS5 BM25",
        "fleet_memory, QMD, INDEX.md",
    ]
    results = _run_without_jieba(queries)
    assert len(results) == len(queries)

    for item in results:
        assert isinstance(item["search_text"], str) and item["search_text"].strip()
        assert isinstance(item["keywords"], list) and len(item["keywords"]) >= 1


# ---------------------------------------------------------------------------
# K5: Extractive-only property test (every keyword is a contiguous substring)
# ---------------------------------------------------------------------------

_CN_TERMS = [
    "梯度下降",
    "随机梯度下降",
    "学习率",
    "语料库",
    "系统架构",
    "反向传播",
    "注意力机制",
    "知识图谱",
    "卷积神经网络",
    "负载均衡",
    "熔断降级",
    "位置编码",
    "消融实验",
    "困惑度",
    "向量检索",
    "科幻小说",
    "黑色电影",
    "银翼杀手",
]

_CN_FRAGMENTS = [
    "我在笔记里",
    "那门课程",
    "这个方案",
    "有哪些区别",
    "怎么排查",
    "为什么会",
    "对比过",
    "以及",
    "直到",
    "关于",
    "和",
    "的",
    "文档记录",
    "实验结论",
]

_EN_TOKENS = [
    "QMD",
    "FTS5",
    "SQLite",
    "RoPE",
    "ALiBi",
    "CS229",
    "FineWeb",
    "Dolma",
    "Grafana",
    "Attention",
    "fleet_memory",
    "bge-m3",
    "INDEX.md",
    "v0.5.1",
    "PyTorch",
    "OpenTelemetry",
]

_SEPARATORS = ["", "", "", " ", "，", "、", "/", "：", "？", "《", "》", "（", "）"]


def _generate_mixed_queries(seed: int, count: int) -> list[str]:
    rng = random.Random(seed)
    queries: list[str] = []
    for _ in range(count):
        n_parts = rng.randint(2, 14)
        parts: list[str] = []
        for idx in range(n_parts):
            bucket = rng.random()
            if bucket < 0.40:
                piece = rng.choice(_CN_TERMS)
            elif bucket < 0.72:
                piece = rng.choice(_CN_FRAGMENTS)
            else:
                piece = rng.choice(_EN_TOKENS)

            if idx > 0:
                sep = rng.choice(_SEPARATORS)
                if sep == "《":
                    parts.append(f"《{piece}》")
                    continue
                if sep == "（":
                    parts.append(f"（{piece}）")
                    continue
                if sep in {"》", "）"}:
                    sep = " "
                parts.append(sep + piece)
            else:
                parts.append(piece)

        if rng.random() < 0.5:
            parts.append("？")
        queries.append("".join(parts))
    return queries


def test_k5_extractive_only_property_randomized_mixed_queries() -> None:
    """K5: Across 250 randomized mixed CN/EN queries, every keyword is an exact
    contiguous substring of the original question (ignoring whitespace)."""
    queries = _generate_mixed_queries(seed=20261121, count=250)
    violations: list[tuple[str, str, tuple[str, ...]]] = []

    for question in queries:
        res = prepare_note_query(question)
        compact_q = _strip_whitespace(question)
        for kw in res.keywords:
            compact_kw = _strip_whitespace(kw)
            if not compact_kw or compact_kw not in compact_q:
                violations.append((question, kw, res.keywords))

    assert not violations, (
        f"Found {len(violations)} extractive-only violations; "
        f"first 5: {violations[:5]!r}"
    )


@pytest.mark.parametrize(
    "question",
    [
        "《Attention Is All You Need》/RoPE 位置编码 v0.5.1 在 INDEX.md 里怎么写？",
        "fleet_memory + bge-m3 + SQLite/FTS5：梯度下降与学习率（2026）",
        "   笔记   索引   系统架构   ",
        "RandomQueryWithoutChinese alpha-beta gamma_delta v1.2.3",
        "单独一个超长中文无空格句子测试随机梯度下降和卷积神经网络与语料库系统架构对比分析报告",
    ],
)
def test_k5_extractive_only_tricky_punctuation_and_identifiers(question: str) -> None:
    """K5: Extractive-only holds under punctuation, identifiers, versions, and extra spaces."""
    res = prepare_note_query(question)
    compact_q = _strip_whitespace(question)
    for kw in res.keywords:
        compact_kw = _strip_whitespace(kw)
        assert compact_kw, f"Empty keyword emitted for {question!r}: {res.keywords!r}"
        assert compact_kw in compact_q, (
            f"Non-extractive keyword {kw!r} not in compact question {compact_q!r}; "
            f"all keywords={res.keywords!r}"
        )


# ---------------------------------------------------------------------------
# K6: Red-team bypasses (zero-width chars, soft hyphen, fullwidth space)
# ---------------------------------------------------------------------------

K6_BYPASS_CASES = [
    pytest.param(
        "讨论梯\u200b度下降问题的课堂笔记在哪里？",
        "梯度下降",
        ("论梯", "度下", "降问"),
        id="k6-zwsp-1plus3-gradient-descent",
    ),
    pytest.param(
        "讨论梯度\u200b下降问题的课堂笔记在哪里？",
        "梯度下降",
        ("论梯", "度下", "降问"),
        id="k6-zwsp-2plus2-gradient-descent",
    ),
    pytest.param(
        "分析系\ufeff统架构设计的评审纪要在哪里？",
        "系统架构",
        ("析系", "统架", "构设"),
        id="k6-bom-1plus3-system-arch",
    ),
    pytest.param(
        "分析系统\ufeff架构设计的评审纪要在哪里？",
        "系统架构",
        ("析系", "统架", "构设"),
        id="k6-bom-2plus2-system-arch",
    ),
    pytest.param(
        "调整学\u00ad习率曲线的实验记录写在哪？",
        "学习率",
        ("整学", "习率", "率曲"),
        id="k6-shy-1plus2-learning-rate",
    ),
    pytest.param(
        "多语言语\u00ad料库清洗流程的文档在哪里？",
        "语料库",
        ("言语", "料库", "库清"),
        id="k6-shy-1plus2-corpus",
    ),
    pytest.param(
        "讨论梯度\u3000下降问题的课堂笔记在哪里？",
        "梯度下降",
        ("论梯", "度下", "降问"),
        id="k6-fullwidth-space-2plus2-gradient-descent",
    ),
    pytest.param(
        "分析系\u3000统架构设计的评审纪要在哪里？",
        "系统架构",
        ("析系", "统架", "构设"),
        id="k6-fullwidth-space-1plus3-system-arch",
    ),
    pytest.param(
        "深度学习笔记里关于随机\u200b梯\u00ad度\ufeff下降的推导写在哪里？",
        "随机梯度下降",
        ("于随", "机梯", "度下", "降的"),
        id="k6-multi-invisible-in-sgd",
    ),
    pytest.param(
        (
            "我在翻找那门机器学习课复习记录时，想不起来关于梯\u200b度下降和拟牛顿法"
            "在《统计学习方法》/CS229 讲义里有哪些区别，这个地方当时是怎么推导的？"
        ),
        "梯度下降",
        ("于梯", "度下", "降和"),
        id="k6-long-sentence-zwsp-bypass",
    ),
]


@pytest.mark.parametrize(
    ("question", "term", "forbidden_cross_word_fragments"),
    K6_BYPASS_CASES,
)
def test_k6_redteam_invisible_and_fullwidth_bypasses(
    question: str,
    term: str,
    forbidden_cross_word_fragments: tuple[str, ...],
) -> None:
    """K6: Bypass chars inside terms must either still recognize the term or pass
    the whole sentence as-is, and NEVER emit cross-word 2-char fragments."""
    res = prepare_note_query(question)

    cross_hits = [frag for frag in forbidden_cross_word_fragments if frag in res.keywords]
    assert not cross_hits, (
        f"Emitted cross-word 2-char fragments {cross_hits!r} for bypass input {question!r}; "
        f"got keywords={res.keywords!r}, search_text={res.search_text!r}"
    )

    recognized = _term_intact(res, term)
    passed_as_is = (res.rewritten is False) and (res.search_text.strip() == question.strip())
    assert recognized or passed_as_is, (
        f"Bypass input neither recognized {term!r} nor passed whole sentence as-is; "
        f"got rewritten={res.rewritten!r}, keywords={res.keywords!r}, "
        f"search_text={res.search_text!r}"
    )


@pytest.mark.parametrize(
    ("question", "term", "forbidden_cross_word_fragments"),
    [
        pytest.param(
            "讨论梯\u200c度下降问题的课堂笔记在哪里？",
            "梯度下降",
            ("论梯", "度下", "降问"),
            id="k6-zwnj-gradient-descent",
        ),
        pytest.param(
            "分析系\u200d统架构设计的评审纪要在哪里？",
            "系统架构",
            ("析系", "统架", "构设"),
            id="k6-zwj-system-arch",
        ),
    ],
)
def test_k6_redteam_additional_zero_width_joiners(
    question: str,
    term: str,
    forbidden_cross_word_fragments: tuple[str, ...],
) -> None:
    """K6: Supplementary zero-width non-joiner (U+200C) and joiner (U+200D) bypasses."""
    res = prepare_note_query(question)

    cross_hits = [frag for frag in forbidden_cross_word_fragments if frag in res.keywords]
    assert not cross_hits, (
        f"Emitted cross-word fragments {cross_hits!r}; got keywords={res.keywords!r}"
    )

    recognized = _term_intact(res, term)
    passed_as_is = (res.rewritten is False) and (res.search_text.strip() == question.strip())
    assert recognized or passed_as_is, (
        f"Neither recognized {term!r} nor passed whole sentence as-is; "
        f"got rewritten={res.rewritten!r}, keywords={res.keywords!r}, "
        f"search_text={res.search_text!r}"
    )

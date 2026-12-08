"""A cold trigram CJK search need not initialize the whole Jieba dictionary."""

from __future__ import annotations

import tempfile
from pathlib import Path

import pytest

from memfw.index.readonly import fts_query_terms


def test_cold_trigram_segmentation_matches_stock_jieba_without_initializing_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    jieba = pytest.importorskip("jieba")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))

    default = jieba.Tokenizer()
    monkeypatch.setattr(jieba, "dt", default)
    monkeypatch.setattr(jieba, "lcut", default.lcut)
    queries = (
        "迁移 Calibrator",
        "当前负责镜像迁移的是哪台机器？",
        "先备份再迁移，NAS 应该怎么配置",
        "恢复旧配置与故障转移计划",
        "山魈和麒麟能念出龘齉齾吗",
        "中华人民共和国东北部的数据库",
        "字典中最长的典型复合词和重复词词频",
        "㐀𠀀与既有字典，幺么诶",
    )
    cold = [fts_query_terms(query, "trigram") for query in queries]
    assert not default.initialized
    assert not (tmp_path / "jieba.cache").exists()

    reference = jieba.Tokenizer()
    reference.FREQ, reference.total = reference.gen_pfdict(reference.get_dict_file())
    reference.initialized = True
    monkeypatch.setattr(jieba, "dt", reference)
    monkeypatch.setattr(jieba, "lcut", reference.lcut)
    assert [fts_query_terms(query, "trigram") for query in queries] == cold


def test_custom_default_dictionary_is_still_used_for_trigram_cjk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    jieba = pytest.importorskip("jieba")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    dictionary = tmp_path / "custom-dictionary.txt"
    dictionary.write_text("迁移方案 10000 n\n迁移 25 v\n方案 20 n\n", encoding="utf-8")

    custom = jieba.Tokenizer(str(dictionary))
    monkeypatch.setattr(jieba, "dt", custom)
    monkeypatch.setattr(jieba, "lcut", custom.lcut)
    assert fts_query_terms("迁移方案 Calibrator", "trigram") == ["迁移方案", "Calibrator"]
    assert custom.initialized


def test_unicode61_keeps_full_segmenter_initialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    jieba = pytest.importorskip("jieba")
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    default = jieba.Tokenizer()
    monkeypatch.setattr(jieba, "dt", default)
    monkeypatch.setattr(jieba, "lcut", default.lcut)
    assert fts_query_terms("备份迁移", "unicode61") == ["备份", "迁移"]
    assert default.initialized


def test_custom_lcut_is_not_bypassed(monkeypatch: pytest.MonkeyPatch) -> None:
    jieba = pytest.importorskip("jieba")
    default = jieba.Tokenizer()
    monkeypatch.setattr(jieba, "dt", default)

    def tokenize(text: str, *, cut_all: bool) -> list[str]:
        assert text == "迁移"
        assert cut_all is False
        return ["自定义分词"]

    monkeypatch.setattr(jieba, "lcut", tokenize)
    assert fts_query_terms("迁移 Calibrator", "trigram") == ["自定义分词", "Calibrator"]
    assert not default.initialized

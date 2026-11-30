"""法规库检索与核验测试：全部用临时目录构造 Markdown，不碰真实法规库。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.services import law_index as li


def make_library(tmp_path: Path) -> Path:
    """在临时目录造一个小法规库：民法典 + 保险法 + 社会保险法（易混名）。"""
    root = tmp_path / "laws-md"
    root.mkdir()

    mfd = root / "民法商法" / "中华人民共和国民法典.md"
    mfd.parent.mkdir(parents=True)
    mfd.write_text(
        """---
title: 中华人民共和国民法典
category: 民法商法
---

# 中华人民共和国民法典

### 第一条
为了保护民事主体的合法权益，调整民事关系，维护社会和经济秩序，制定本法。

### 第五百七十七条
当事人一方不履行合同义务或者履行合同义务不符合约定的，应当承担继续履行、采取补救措施或者赔偿损失等违约责任。
""",
        encoding="utf-8",
    )

    ins = root / "民法商法" / "中华人民共和国保险法.md"
    ins.write_text(
        """---
title: 中华人民共和国保险法
---

# 中华人民共和国保险法

### 第一条
为了规范保险活动，保护保险活动当事人的合法权益，制定本法。
""",
        encoding="utf-8",
    )

    # 名称相近但不同的法，用于验证不会串库
    sic = root / "社会法" / "中华人民共和国社会保险法.md"
    sic.parent.mkdir(parents=True)
    sic.write_text(
        """---
title: 中华人民共和国社会保险法
---

# 中华人民共和国社会保险法

### 第一条
为了规范社会保险关系，维护公民参加社会保险和享受社会保险待遇的合法权益，制定本法。
""",
        encoding="utf-8",
    )

    index = {
        "generated_at": "2026-11-30T00:00:00",
        "files": {
            "民法商法/中华人民共和国民法典.docx": {
                "ok": True,
                "title": "中华人民共和国民法典",
                "category": "民法商法",
                "articles": 2,
                "md": "民法商法/中华人民共和国民法典.md",
                "source_file": "民法商法/中华人民共和国民法典.docx",
            },
            "民法商法/中华人民共和国保险法.docx": {
                "ok": True,
                "title": "中华人民共和国保险法",
                "category": "民法商法",
                "articles": 1,
                "md": "民法商法/中华人民共和国保险法.md",
                "source_file": "民法商法/中华人民共和国保险法.docx",
            },
            "社会法/中华人民共和国社会保险法.docx": {
                "ok": True,
                "title": "中华人民共和国社会保险法",
                "category": "社会法",
                "articles": 1,
                "md": "社会法/中华人民共和国社会保险法.md",
                "source_file": "社会法/中华人民共和国社会保险法.docx",
            },
            # 失败条目不应进索引
            "地方性法规/坏文件.docx": {"ok": False, "error": "不识别的容器格式"},
        },
    }
    (root / "_index.json").write_text(json.dumps(index, ensure_ascii=False), encoding="utf-8")
    return root


@pytest.fixture()
def library(tmp_path: Path) -> dict[str, li.LawDoc]:
    return li.load_index(make_library(tmp_path))


# --------------------------------------------------------------------------- #
# 中文数字
# --------------------------------------------------------------------------- #
def test_chinese_to_int():
    assert li.chinese_to_int("十") == 10
    assert li.chinese_to_int("一") == 1
    assert li.chinese_to_int("二十") == 20
    assert li.chinese_to_int("一百") == 100
    assert li.chinese_to_int("一百零一") == 101
    assert li.chinese_to_int("第五百七十七") == 577
    assert li.chinese_to_int("一千二百六十") == 1260


# --------------------------------------------------------------------------- #
# 索引与解析
# --------------------------------------------------------------------------- #
def test_load_index_skips_failed_entries(library):
    assert len(library) == 3
    assert "坏文件" not in "".join(library.keys())


def test_load_index_missing_returns_empty(tmp_path):
    assert li.load_index(tmp_path / "不存在") == {}


def test_parse_articles(library):
    doc = li.find_law(library, "中华人民共和国民法典")
    assert doc is not None
    arts = li.parse_articles(doc.md_path.read_text(encoding="utf-8"))
    assert "第五百七十七条" in arts
    assert "违约责任" in arts["第五百七十七条"]


# --------------------------------------------------------------------------- #
# 精确查找：名称归一
# --------------------------------------------------------------------------- #
def test_find_law_accepts_short_name(library):
    """模型常写「民法典」，应能命中《中华人民共和国民法典》。"""
    assert li.find_law(library, "民法典") is not None
    assert li.find_law(library, "《民法典》") is not None


def test_find_law_does_not_confuse_similar_names(library):
    """「保险法」不能命中「社会保险法」——这是按文件名匹配会犯的错。"""
    doc = li.find_law(library, "保险法")
    assert doc is not None
    assert doc.title == "中华人民共和国保险法"
    assert doc.title != "中华人民共和国社会保险法"

    doc2 = li.find_law(library, "社会保险法")
    assert doc2 is not None
    assert doc2.title == "中华人民共和国社会保险法"


# --------------------------------------------------------------------------- #
# 条文查找
# --------------------------------------------------------------------------- #
def test_lookup_article_hit(library):
    hit, status = li.lookup_article(library, "民法典", "第五百七十七条")
    assert hit is not None
    assert status == li.STATUS_CONFIRMED
    assert "继续履行" in hit.text


def test_lookup_article_missing_article(library):
    hit, status = li.lookup_article(library, "民法典", "第九千九百九十九条")
    assert hit is None
    assert status == li.STATUS_ARTICLE_MISSING


def test_lookup_article_missing_law(library):
    hit, status = li.lookup_article(library, "反垄断法", "第一条")
    assert hit is None
    assert status == li.STATUS_LAW_MISSING


# --------------------------------------------------------------------------- #
# 核验
# --------------------------------------------------------------------------- #
def test_verify_confirmed_when_content_matches(library):
    r = li.verify_citation(
        library,
        "中华人民共和国民法典",
        "第五百七十七条",
        "当事人一方不履行合同义务或者履行合同义务不符合约定的，应当承担继续履行、采取补救措施或者赔偿损失等违约责任。",
    )
    assert r.status == li.STATUS_CONFIRMED
    assert r.ok is True
    assert "继续履行" in r.library_text


def test_verify_allows_summarized_content(library):
    """模型概括条文（不是逐字照抄）也应判为一致。"""
    r = li.verify_citation(
        library,
        "民法典",
        "第五百七十七条",
        "一方不履行合同义务的，应承担继续履行、补救措施或赔偿损失等违约责任。",
    )
    assert r.status == li.STATUS_CONFIRMED


def test_verify_detects_content_mismatch(library):
    """条号对但内容记串了，必须识别为不符。"""
    r = li.verify_citation(
        library,
        "民法典",
        "第五百七十七条",
        "当事人可以约定一方违约时向对方支付违约金，也可以约定损失赔偿额的计算方法。",
    )
    assert r.status == li.STATUS_CONTENT_MISMATCH
    assert "不符" in r.message
    assert r.library_text, "应给出库中原文供人工对照"


def test_verify_reports_missing_law(library):
    r = li.verify_citation(library, "反垄断法", "第一条", "禁止垄断协议。")
    assert r.status == li.STATUS_LAW_MISSING
    assert "没有" in r.message


def test_verify_reports_missing_article(library):
    r = li.verify_citation(library, "民法典", "第九千九百九十九条", "随便写的内容。")
    assert r.status == li.STATUS_ARTICLE_MISSING


def test_verify_without_library_never_claims_confirmed():
    """法规库没建立时，绝不能把引用标成已核验。"""
    r = li.verify_citation({}, "民法典", "第五百七十七条", "随便。")
    assert r.status == li.STATUS_LIBRARY_ABSENT
    assert r.ok is False


# --------------------------------------------------------------------------- #
# 全文检索
# --------------------------------------------------------------------------- #
def test_search_text_finds_by_keyword(library):
    hits = li.search_text(library, ["违约责任", "继续履行"])
    assert hits
    doc, article, text = hits[0]
    assert article == "第五百七十七条"
    assert "继续履行" in text


def test_search_text_empty_keywords(library):
    assert li.search_text(library, []) == []
    assert li.search_text(library, ["", "  "]) == []


def test_search_text_respects_min_hits(library):
    """要求两个关键词同时命中时，只含一个关键词的条文不应返回。"""
    strict = li.search_text(library, ["违约责任", "完全不存在词"], min_hits=2)
    assert strict == []


# --------------------------------------------------------------------------- #
# 法规库路径（外部公共库，后台配置）
# --------------------------------------------------------------------------- #
def test_law_md_dir_defaults_to_none(monkeypatch):
    """未配置法规库时返回 None —— 绝不能悄悄回落到项目内的某个目录。

    法规库是多个应用共用的外部资源，路径只能来自后台配置或环境变量；
    返回 None 时检索判为「库未建立」，报告里的引用全部标待核实。
    """
    from app import settings

    monkeypatch.delenv("LDR_LAW_MD_DIR", raising=False)
    assert settings.law_md_dir() is None


def test_law_md_dir_env_override(monkeypatch, tmp_path):
    from app import settings

    monkeypatch.setenv("LDR_LAW_MD_DIR", str(tmp_path / "custom"))
    assert settings.law_md_dir() == (tmp_path / "custom")


def test_inspect_library_ok(tmp_path):
    """指向带 _index.json 的目录时报告成功，并统计法与条文数。"""
    lib = make_library(tmp_path)
    info = li.inspect_library(lib)

    assert info.ok is True
    assert info.error == ""
    assert info.laws == 3
    assert info.articles == 4
    assert "3 部法" in info.summary


def test_inspect_library_missing_dir(tmp_path):
    info = li.inspect_library(tmp_path / "不存在")

    assert info.ok is False
    assert "目录不存在" in info.error


def test_inspect_library_not_a_dir(tmp_path):
    file_path = tmp_path / "x.json"
    file_path.write_text("{}", encoding="utf-8")
    info = li.inspect_library(file_path)

    assert info.ok is False
    assert "不是目录" in info.error


def test_inspect_library_without_index(tmp_path):
    """空目录（没有 _index.json）必须判为不可用，而不是当成空库静默通过。"""
    empty = tmp_path / "empty"
    empty.mkdir()
    info = li.inspect_library(empty)

    assert info.ok is False
    assert "_index.json" in info.error


def test_inspect_library_empty_index(tmp_path):
    lib = tmp_path / "lib"
    lib.mkdir()
    (lib / "_index.json").write_text('{"files": {}}', encoding="utf-8")
    info = li.inspect_library(lib)

    assert info.ok is False
    assert "没有可用的法规记录" in info.error


def test_inspect_library_none_and_blank():
    assert li.inspect_library(None).ok is False
    assert "未填写" in li.inspect_library(None).error
    assert li.inspect_library(Path("   ")).ok is False


def test_inspect_library_warns_missing_markdown(tmp_path):
    """索引里有记录但 Markdown 文件丢失时，仍算可用，但要给出警告。"""
    lib = make_library(tmp_path)
    (lib / "民法商法" / "中华人民共和国民法典.md").unlink()
    info = li.inspect_library(lib)

    assert info.ok is True
    assert info.warnings
    assert "缺少 Markdown 文件" in info.warnings[0]


def test_index_written_compactly(tmp_path, monkeypatch):
    """索引以紧凑 JSON 写出，避免 19736 条记录因缩进多占数 MB。"""
    import sys

    sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
    import build_law_markdown as b

    root = tmp_path / "laws"
    out = tmp_path / "lawdb"
    root.mkdir()
    src = root / "测试法.docx"
    src.write_bytes(b"PK\x03\x04")  # 内容无关，转换会失败但索引仍会写出
    b.build(root, out)
    index = out / "_index.json"
    assert index.exists()
    raw = index.read_text(encoding="utf-8")
    assert "\n  " not in raw[:80], "索引应为紧凑格式（无缩进）"
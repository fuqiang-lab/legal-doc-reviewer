"""Markdown → Word 渲染测试（离线、只依赖 python-docx）。

重点回归：报告里的 Markdown 表格必须变成**真正的 Word 表格**，
不能在 Word 里退化成一行行带竖线的普通段落。
"""

from __future__ import annotations

import docx
import pytest
from docx.enum.text import WD_ALIGN_PARAGRAPH

from app.services import markdown_docx

TABLE_MD = """\
**法规依据**

| 法律 | 条文 | 要点 | 来源 | 核验 |
|---|:---:|---:|---|---|
| 中华人民共和国民法典 | 第四百六十五条 | 依法成立的合同，受法律保护。 | 2020 年通过 | ✓ 已核验 |
| 中华人民共和国民事诉讼法 | 第三十五条 | 当事人可以书面协议选择管辖法院。 | 2021 年修正 | ✓ 已核验 |

以下是表格之后的说明文字。
"""


def build(md: str):
    document = docx.Document()
    markdown_docx.render_markdown(document, md)
    return document


def body_texts(document) -> list[str]:
    """按文档顺序取所有段落文字（含表格单元格里的段落）。"""
    out: list[str] = []
    for paragraph in document.paragraphs:
        out.append(paragraph.text)
    for table in document.tables:
        for row in table.rows:
            for cell in row.cells:
                out.append(cell.text)
    return out


# --------------------------------------------------------------------------- #
# 表格
# --------------------------------------------------------------------------- #
def test_markdown_table_becomes_real_word_table():
    document = build(TABLE_MD)

    assert len(document.tables) == 1, "Markdown 表格必须转成 Word 表格"
    table = document.tables[0]
    assert len(table.rows) == 3, "1 行表头 + 2 行数据"
    assert len(table.columns) == 5
    assert [c.text for c in table.rows[0].cells] == ["法律", "条文", "要点", "来源", "核验"]
    assert table.rows[1].cells[0].text == "中华人民共和国民法典"
    assert table.rows[2].cells[1].text == "第三十五条"


def test_table_separator_row_is_not_rendered():
    document = build(TABLE_MD)
    for paragraph in document.paragraphs:
        assert paragraph.text.strip() != "|---|:---:|---:|---|---|"
    # 表头行也不能再以段落形式出现
    assert not any(p.text.strip().startswith("| 法律") for p in document.paragraphs)


def test_table_rows_do_not_leak_into_paragraphs():
    document = build(TABLE_MD)
    pipe_paragraphs = [p.text for p in document.paragraphs if "|" in p.text]
    assert pipe_paragraphs == [], f"表格内容不应再以竖线段落出现：{pipe_paragraphs}"


def test_table_header_is_bold_and_repeats_across_pages():
    document = build(TABLE_MD)
    table = document.tables[0]

    header_run = table.rows[0].cells[0].paragraphs[0].runs[0]
    assert header_run.bold is True, "表头必须加粗"
    data_run = table.rows[1].cells[0].paragraphs[0].runs[0]
    assert data_run.bold is not True

    tr_pr = table.rows[0]._tr.trPr
    assert tr_pr is not None
    xml = tr_pr.xml
    assert "tblHeader" in xml, "表头行需设置跨页重复"


def test_table_header_is_shaded():
    document = build(TABLE_MD)
    table = document.tables[0]
    assert "F2F4F7" in table.rows[0].cells[0]._tc.xml
    assert "F2F4F7" not in table.rows[1].cells[0]._tc.xml


def test_table_alignment_from_separator_row():
    document = build(TABLE_MD)
    table = document.tables[0]
    body_row = table.rows[1]

    assert body_row.cells[0].paragraphs[0].alignment == WD_ALIGN_PARAGRAPH.LEFT
    assert body_row.cells[1].paragraphs[0].alignment == WD_ALIGN_PARAGRAPH.CENTER
    assert body_row.cells[2].paragraphs[0].alignment == WD_ALIGN_PARAGRAPH.RIGHT


def test_table_cell_inline_bold_and_line_break():
    document = build("| 项目 | 内容 |\n|---|---|\n| **甲方** | 甲<br>乙 |")
    table = document.tables[0]
    cell = table.rows[1].cells[0]
    assert cell.text == "甲方"
    assert cell.paragraphs[0].runs[0].bold is True
    assert len(table.rows[1].cells[1].paragraphs[0].runs) == 2


def test_table_escaped_pipe_stays_in_one_cell():
    document = build("| 主张 | 结果 |\n|---|---|\n| 甲\\|乙 | 支持 |")
    table = document.tables[0]
    assert table.rows[1].cells[0].text == "甲|乙"
    assert len(table.columns) == 2


def test_table_ragged_rows_are_padded():
    document = build("| A | B | C |\n|---|---|---|\n| 1 |\n| 1 | 2 | 3 | 4 |")
    table = document.tables[0]
    assert len(table.columns) == 4, "多出来的单元格要能装下"
    assert len(table.rows) == 3


def test_long_text_column_gets_most_width():
    document = build(TABLE_MD)
    table = document.tables[0]
    widths = [int(cell.width) for cell in table.rows[0].cells]
    assert widths[2] > widths[0], "「要点」这种长文本列必须比「法律」宽"
    assert widths[2] > widths[4]


def test_table_width_fits_page():
    document = build(TABLE_MD)
    table = document.tables[0]
    section = document.sections[-1]
    usable = int(section.page_width) - int(section.left_margin) - int(section.right_margin)
    assert sum(int(cell.width) for cell in table.rows[0].cells) <= usable
    assert all(int(cell.width) > 0 for cell in table.rows[0].cells)


def test_table_keeps_document_order():
    document = build(TABLE_MD)
    tags = [child.tag.split("}")[-1] for child in document.element.body.iterchildren()]
    assert tags.index("tbl") < len(tags) - 1
    # 表格之后的说明文字必须仍在表格之后
    table_pos = tags.index("tbl")
    tail = [p.text for p in document.paragraphs]
    assert tail[-1] == "以下是表格之后的说明文字。"
    assert table_pos > 0


# --------------------------------------------------------------------------- #
# 非表格语法
# --------------------------------------------------------------------------- #
def test_pipe_line_without_separator_is_paragraph():
    """只含竖线的普通句子不能被误判成表格。"""
    document = build("原告主张 | 被告抗辩\n这是一句普通文字。")
    assert document.tables == []
    assert any("原告主张 | 被告抗辩" in p.text for p in document.paragraphs)


def test_headings_lists_quotes_and_bold():
    md = """\
# 一级标题

## 二级标题

- 一级条目
  - 二级条目

> 引用说明

**小标题**
"""
    document = build(md)
    headings = [(p.style.name, p.text) for p in document.paragraphs if p.style.name.startswith("Heading")]
    assert ("Heading 2", "一级标题") in headings
    assert ("Heading 3", "二级标题") in headings

    styles = [(p.style.name, p.text) for p in document.paragraphs]
    assert ("List Bullet", "一级条目") in styles
    assert ("List Bullet 2", "二级条目") in styles

    quote = next(p for p in document.paragraphs if p.text == "引用说明")
    assert quote.runs[0].italic is True

    bold_para = next(p for p in document.paragraphs if p.text == "小标题")
    assert bold_para.runs[0].bold is True


def test_crlf_and_empty_input():
    document = build("第一行\r\n第二行\r\n")
    assert [p.text for p in document.paragraphs] == ["第一行", "第二行"]

    empty = build("")
    assert empty.paragraphs == []


def test_horizontal_rule_is_skipped():
    document = build("上文\n\n---\n\n下文")
    assert [p.text for p in document.paragraphs] == ["上文", "下文"]

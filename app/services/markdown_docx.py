"""Markdown → Word（.docx）渲染。

只覆盖三步报告实际用到的子集：标题、段落、列表（含二级缩进）、引用块、
表格、行内 ``**粗体**`` / `` `代码` `` / ``<br>`` 换行。

刻意不引入第三方 Markdown 库，也**不做 HTML**（docx 里只有纯文本 run，天然没有注入面）。
模块只依赖 python-docx，不碰数据库 / 网络，可直接单测（见 tests/test_markdown_docx.py）。
"""

from __future__ import annotations

import re

# --------------------------------------------------------------------------- #
# 语法识别
# --------------------------------------------------------------------------- #
# 表格分隔行：| --- | :---: | ---: |
_SEP_CELL_RE = re.compile(r"^:?-+:?$")
_HEADING_RE = re.compile(r"^(#{1,6})\s*(.+)$")
_BULLET_RE = re.compile(r"^(\s*)[-*+]\s+(.+)$")
_HR_RE = re.compile(r"^\s{0,3}([-*_])(?:\s*\1){2,}\s*$")
_WHOLE_BOLD_RE = re.compile(r"^\*\*(.+?)\*\*$")
_INLINE_RE = re.compile(r"(\*\*.+?\*\*|`[^`]+`)")
_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)


# --------------------------------------------------------------------------- #
# 表格行解析
# --------------------------------------------------------------------------- #
def split_table_row(line: str) -> list[str]:
    """按未转义的 ``|`` 切分一行表格，去掉首尾竖线，``\\|`` 还原成 ``|``。"""
    text = line.strip()
    if text.startswith("|"):
        text = text[1:]
    if text.endswith("|") and not text.endswith("\\|"):
        text = text[:-1]

    cells: list[str] = []
    buf: list[str] = []
    escaped = False
    for ch in text:
        if escaped:
            buf.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == "|":
            cells.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    cells.append("".join(buf).strip())
    return cells


def _is_sep_cell(cell: str) -> bool:
    return bool(_SEP_CELL_RE.match(cell.strip()))


def is_table_start(lines: list[str], index: int) -> bool:
    """``index`` 处是否是 Markdown 表格的表头行（下一行是分隔行）。"""
    if index + 1 >= len(lines):
        return False
    head, sep = lines[index], lines[index + 1]
    if "|" not in head or "|" not in sep:
        return False
    sep_cells = split_table_row(sep)
    if len([c for c in sep_cells if c]) < 2:
        return False
    if not all(_is_sep_cell(c) for c in sep_cells if c):
        return False
    return len([c for c in split_table_row(head) if c]) >= 2


def parse_table(lines: list[str], start: int) -> tuple[list[str], list[str], list[list[str]], int]:
    """从 ``start``（表头行）解析整张表，返回 (表头, 对齐, 数据行, 表格之后的行号)。"""
    header = split_table_row(lines[start])
    aligns = [_align_of(c) for c in split_table_row(lines[start + 1])]

    rows: list[list[str]] = []
    i = start + 2
    while i < len(lines):
        line = lines[i]
        if not line.strip() or "|" not in line:
            break
        rows.append(split_table_row(line))
        i += 1

    ncols = max([len(header)] + [len(r) for r in rows]) or 1
    return _pad(header, ncols), _pad(aligns, ncols), [_pad(r, ncols) for r in rows], i


def _align_of(cell: str) -> str:
    cell = cell.strip()
    if cell.startswith(":") and cell.endswith(":"):
        return "center"
    if cell.endswith(":"):
        return "right"
    return "left"


def _pad(values: list[str], size: int, filler: str = "") -> list[str]:
    return list(values) + [filler] * (size - len(values))


# --------------------------------------------------------------------------- #
# 行内格式
# --------------------------------------------------------------------------- #
def _plain(text: str) -> str:
    """去掉行内标记，只留文字（用于测算列宽）。"""
    text = re.sub(r"\*\*(.+?)\*\*", r"\1", text)
    text = re.sub(r"`([^`]+)`", r"\1", text)
    return _BR_RE.sub("", text)


def _add_runs(paragraph, text: str, *, bold: bool, italic: bool, size, font_name: str | None) -> None:
    """写入一段文字，``<br>`` 变成 Word 换行。"""
    chunks = _BR_RE.split(text)
    for idx, chunk in enumerate(chunks):
        run = paragraph.add_run(chunk)
        run.bold = bool(bold)
        run.italic = bool(italic)
        if size is not None:
            run.font.size = size
        if font_name:
            run.font.name = font_name
        if idx < len(chunks) - 1:
            run.add_break()


def add_inline_runs(
    paragraph,
    text: str,
    *,
    bold: bool = False,
    italic: bool = False,
    size=None,
    font_name: str | None = None,
) -> None:
    """把 ``**粗体**`` / `` `代码` `` 拆成带格式的 run 写进段落。"""
    for part in _INLINE_RE.split(text or ""):
        if not part:
            continue
        part_bold, part_font = bold, font_name
        body = part
        if len(part) > 4 and part.startswith("**") and part.endswith("**"):
            body, part_bold = part[2:-2], True
        elif len(part) > 2 and part.startswith("`") and part.endswith("`"):
            body, part_font = part[1:-1], "Consolas"
        _add_runs(
            paragraph, body, bold=part_bold, italic=italic, size=size, font_name=part_font
        )


# --------------------------------------------------------------------------- #
# 表格渲染
# --------------------------------------------------------------------------- #
def _usable_width(document) -> int:
    """版心宽度（EMU）：页宽减去左右页边距。"""
    section = document.sections[-1]
    page = int(section.page_width or 0)
    left = int(section.left_margin or 0)
    right = int(section.right_margin or 0)
    usable = page - left - right
    return usable if usable > 0 else 9360 * 635  # 6.5 英寸兜底


def _column_widths(header: list[str], rows: list[list[str]], total: int) -> list[int]:
    """按内容长度分配列宽（单位 twip，1/20 磅）：长文本列变宽，短列不被挤没。"""
    weights: list[float] = []
    for col in range(len(header)):
        lengths = [len(_plain(header[col]))] + [len(_plain(r[col])) for r in rows]
        lengths = [min(v, 60) for v in lengths]  # 单个超长单元格不独占版面
        avg = sum(lengths) / len(lengths)
        peak = max(lengths)
        weights.append(max(4.0, 0.45 * avg + 0.55 * peak))

    total_weight = sum(weights) or float(len(weights))
    # 开方后再归一：长文本列（要点）不会把版面吃光，短列也不会被压成一行三字
    fracs = [(w / total_weight) ** 0.6 for w in weights]
    total_frac = sum(fracs)
    fracs = [f / total_frac for f in fracs]
    # 收敛到 [7%, 85%]
    for _ in range(3):
        fracs = [min(max(f, 0.07), 0.85) for f in fracs]
        scale = sum(fracs)
        fracs = [f / scale for f in fracs]
    widths = [max(int(total * f), 1) for f in fracs]
    widths[-1] = max(total - sum(widths[:-1]), 1)
    return widths


def _shade(cell, fill: str) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    tc_pr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:val"), "clear")
    shd.set(qn("w:color"), "auto")
    shd.set(qn("w:fill"), fill)
    tc_pr.append(shd)


def _fix_table_width(table, widths: list[int]) -> None:
    """固定表格总宽与每列网格宽：Word 与 LibreOffice 都按 gridCol 排版。"""
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Twips

    total = sum(widths)
    for column, width in zip(table.columns, widths):
        column.width = Twips(width)
    for row in table.rows:
        for cell, width in zip(row.cells, widths):
            cell.width = Twips(width)

    tbl_pr = table._tbl.tblPr
    tbl_w = tbl_pr.find(qn("w:tblW"))
    if tbl_w is None:  # 需要插到 tblPr 里 tblW 规定的位置，否则 XML 结构不合规
        tbl_w = OxmlElement("w:tblW")
        tbl_pr.insert_element_before(
            tbl_w,
            "w:jc",
            "w:tblCellSpacing",
            "w:tblInd",
            "w:tblBorders",
            "w:shd",
            "w:tblLayout",
            "w:tblCellMar",
            "w:tblLook",
            "w:tblCaption",
            "w:tblDescription",
        )
    tbl_w.set(qn("w:type"), "dxa")
    tbl_w.set(qn("w:w"), str(total))


def add_table(
    document,
    header: list[str],
    aligns: list[str],
    rows: list[list[str]],
    *,
    font_size: float = 9.0,
) -> None:
    """把解析好的表格写成真正的 Word 表格（表头加粗、跨页重复、灰色底纹）。"""
    from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.shared import Pt

    ncols = len(header)
    table = document.add_table(rows=1 + len(rows), cols=ncols)
    table.style = "Table Grid"
    table.autofit = False  # 固定布局，列宽才按内容分配生效

    widths = _column_widths(header, rows, _usable_width(document) // 635)  # EMU → twip
    _fix_table_width(table, widths)

    alignment = {
        "left": WD_ALIGN_PARAGRAPH.LEFT,
        "center": WD_ALIGN_PARAGRAPH.CENTER,
        "right": WD_ALIGN_PARAGRAPH.RIGHT,
    }
    size = Pt(font_size)

    for row_index, values in enumerate([header] + rows):
        row = table.rows[row_index]
        is_header = row_index == 0
        for col_index, value in enumerate(values):
            cell = row.cells[col_index]
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.TOP
            paragraph = cell.paragraphs[0]
            paragraph.paragraph_format.space_before = Pt(0)
            paragraph.paragraph_format.space_after = Pt(0)
            paragraph.alignment = alignment.get(aligns[col_index], WD_ALIGN_PARAGRAPH.LEFT)
            add_inline_runs(paragraph, value, bold=is_header, size=size)
        if is_header:
            tr_pr = row._tr.get_or_add_trPr()
            tbl_header = OxmlElement("w:tblHeader")  # 跨页时重复表头
            tbl_header.set(qn("w:val"), "true")
            tr_pr.append(tbl_header)
            for cell in row.cells:
                _shade(cell, "F2F4F7")


# --------------------------------------------------------------------------- #
# 正文渲染
# --------------------------------------------------------------------------- #
def render_markdown(document, markdown: str, *, base_level: int = 1) -> None:
    """把 Markdown 正文追加到 ``document`` 末尾（标题级别以 ``base_level`` 起算）。"""
    from docx.shared import Pt

    text = (markdown or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    index = 0
    while index < len(lines):
        line = lines[index].rstrip()

        # 空行 / 分割线：不产生内容
        if not line.strip():
            index += 1
            continue
        if _HR_RE.match(line):
            index += 1
            continue

        # 表格：必须整块吃掉，不能按段落逐行落到 else 分支
        if is_table_start(lines, index):
            header, aligns, rows, index = parse_table(lines, index)
            add_table(document, header, aligns, rows)
            continue

        stripped = line.strip()

        heading = _HEADING_RE.match(stripped)
        if heading:
            level = min(len(heading.group(1)) + base_level, 4)
            title = _plain(heading.group(2)).strip()
            if title:
                document.add_heading(title, level=level)
            index += 1
            continue

        bullet = _BULLET_RE.match(line)
        if bullet:
            indent = len(bullet.group(1).expandtabs(2))
            style = "List Bullet" if indent < 2 else ("List Bullet 2" if indent < 4 else "List Bullet 3")
            paragraph = document.add_paragraph(style=style)
            add_inline_runs(paragraph, bullet.group(2))
            index += 1
            continue

        if stripped.startswith(">"):
            quote = stripped.lstrip(">").strip()
            paragraph = document.add_paragraph()
            if quote:
                add_inline_runs(paragraph, quote, italic=True)
                for run in paragraph.runs:
                    run.italic = True
            index += 1
            continue

        # 整行加粗（报告里的小标题，如 **主张与立场**）
        whole_bold = _WHOLE_BOLD_RE.match(stripped)
        if whole_bold:
            paragraph = document.add_paragraph()
            paragraph.paragraph_format.space_before = Pt(6)
            add_inline_runs(paragraph, whole_bold.group(1), bold=True)
            index += 1
            continue

        paragraph = document.add_paragraph()
        add_inline_runs(paragraph, stripped)
        index += 1

"""附件脱敏副本（deidentify）测试。

覆盖：docx 正文/表格/页眉、pdf 文字层、《.doc 转换注入、图片留痕、失败降级、不抛异常。
全部离线：脱敏规则用内存文档，.doc 转换器用假实现。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.services import deidentify
from app.services.redact_rules import parse_rules

ID_CARD = "110101199003078234"
PHONE = "13812345678"

# 只保留两条规则，避免测试依赖默认规则文档的具体内容
DOC = """
## 身份证号 | 身份证 | 10
```regex
(?<!\\d)[1-9]\\d{5}(?:19|20)\\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\\d|3[01])\\d{3}[\\dXx](?!\\d)
```

## 手机号 | 手机号 | 30
```regex
(?<!\\d)1[3-9]\\d{9}(?!\\d)
```

## 人名 | 人名 | 16 | person
```regex
(?:原告|被告)[：:\\s]{0,3}([\\u4e00-\\u9fa5]{2,4}?)(?=[，,。；;、]|$)
```
"""


@pytest.fixture()
def redact_fn():
    return deidentify.default_redact_fn(DOC)


def make_docx(path: Path, paragraphs: list[str], table: list[list[str]] | None = None) -> Path:
    import docx

    document = docx.Document()
    for line in paragraphs:
        document.add_paragraph(line)
    if table:
        shape = document.add_table(rows=len(table), cols=len(table[0]))
        for r, row in enumerate(table):
            for c, value in enumerate(row):
                shape.cell(r, c).text = value
    path.parent.mkdir(parents=True, exist_ok=True)
    document.save(str(path))
    return path


# --------------------------------------------------------------------------- #
# docx
# --------------------------------------------------------------------------- #
def test_docx_body_and_table_are_masked(tmp_path, redact_fn):
    src = make_docx(
        tmp_path / "起诉状.docx",
        [f"原告：张三，身份证号 {ID_CARD}，电话 {PHONE}。"],
        [["原告张三", f"联系 {PHONE}"]],
    )
    out = deidentify.make_masked_copy(src, tmp_path / "out", "起诉状.docx", redact_fn=redact_fn)

    assert out.ok, out.error
    assert out.path is not None and out.path.exists()
    assert out.replaced >= 3

    import docx

    masked = docx.Document(str(out.path))
    body = "\n".join(p.text for p in masked.paragraphs)
    assert ID_CARD not in body
    assert PHONE not in body
    assert "张三" not in body
    assert "[身份证#1]" in body
    assert "ZS" in body

    cells = [c.text for row in masked.tables[0].rows for c in row.cells]
    joined = "\n".join(cells)
    assert PHONE not in joined, "表格里也必须脱敏"
    assert "[手机号#1]" in joined


def test_docx_original_is_untouched(tmp_path, redact_fn):
    src = make_docx(tmp_path / "起诉状.docx", [f"身份证 {ID_CARD}"])
    before = src.read_bytes()
    deidentify.make_masked_copy(src, tmp_path / "out", "起诉状.docx", redact_fn=redact_fn)
    assert src.read_bytes() == before, "生成副本不得改动原件"


def test_docx_masked_filename_keeps_extension(tmp_path, redact_fn):
    src = make_docx(tmp_path / "证据材料.docx", ["正文"])
    out = deidentify.make_masked_copy(src, tmp_path / "out", "证据材料.docx", redact_fn=redact_fn)
    assert out.path is not None
    assert out.path.name == "证据材料.masked.docx"
    assert deidentify.masked_name("a/b/合同.pdf") == "合同.masked.pdf"


def test_docx_without_sensitive_data_still_produces_copy(tmp_path, redact_fn):
    src = make_docx(tmp_path / "合同.docx", ["本合同自签订之日起生效。"])
    out = deidentify.make_masked_copy(src, tmp_path / "out", "合同.docx", redact_fn=redact_fn)
    assert out.ok
    assert out.replaced == 0, "无敏感信息时替换数应为 0，但仍要产出可提交的副本"


def test_corrupt_docx_returns_failed_not_raises(tmp_path, redact_fn):
    bad = tmp_path / "坏的.docx"
    bad.write_bytes(b"not a zip at all")
    out = deidentify.make_masked_copy(bad, tmp_path / "out", "坏的.docx", redact_fn=redact_fn)
    assert out.status == deidentify.STATUS_FAILED
    assert out.error
    assert out.path is None


# --------------------------------------------------------------------------- #
# pdf
# --------------------------------------------------------------------------- #
def test_pdf_text_layer_is_scrubbed(tmp_path, redact_fn):
    import pymupdf

    pdf = pymupdf.open()
    page = pdf.new_page()
    page.insert_text((72, 90), f"Call 13812345678 now", fontsize=12)
    src = tmp_path / "材料.pdf"
    pdf.save(str(src))
    pdf.close()

    out = deidentify.make_masked_copy(src, tmp_path / "out", "材料.pdf", redact_fn=redact_fn)
    assert out.ok, out.error

    check = pymupdf.open(str(out.path))
    try:
        text = "".join(p.get_text() for p in check)
    finally:
        check.close()
    assert PHONE not in text, "PDF 文字层不得残留原始号码"


def test_pdf_page_count_preserved(tmp_path, redact_fn):
    import pymupdf

    pdf = pymupdf.open()
    for i in range(3):
        page = pdf.new_page()
        page.insert_text((72, 90), f"page {i}", fontsize=12)
    src = tmp_path / "多页.pdf"
    pdf.save(str(src))
    pdf.close()

    out = deidentify.make_masked_copy(src, tmp_path / "out", "多页.pdf", redact_fn=redact_fn)
    assert out.ok
    check = pymupdf.open(str(out.path))
    try:
        assert check.page_count == 3
    finally:
        check.close()


# --------------------------------------------------------------------------- #
# 其它类型
# --------------------------------------------------------------------------- #
def test_image_copy_is_flagged_not_claimed_masked(tmp_path, redact_fn):
    from PIL import Image

    img = tmp_path / "证据.png"
    Image.new("RGB", (16, 16), "white").save(str(img))

    out = deidentify.make_masked_copy(img, tmp_path / "out", "证据.png", redact_fn=redact_fn)
    # 图片无法在不做 OCR 的前提下脱敏：状态必须是 skipped 且带原因，不能谎报 ok
    assert out.status == deidentify.STATUS_SKIPPED
    assert "OCR" in out.error
    assert out.path is not None and out.path.exists()


def test_doc_uses_injected_converter(tmp_path, redact_fn):
    src = tmp_path / "旧文书.doc"
    src.write_bytes(b"\xd0\xcf\x11\xe0 legacy")

    produced_dir: list[Path] = []

    def fake_convert(source: Path, out_dir: Path) -> tuple[bool, str]:
        produced_dir.append(out_dir)
        make_docx(out_dir / (source.stem + ".docx"), ["原告：张三"])
        return True, ""

    out = deidentify.make_masked_copy(
        src, tmp_path / "out", "旧文书.doc", redact_fn=redact_fn, convert_fn=fake_convert
    )
    assert out.ok, out.error
    assert produced_dir, "必须调用注入的转换器"

    import docx

    masked = docx.Document(str(out.path))
    text = "\n".join(p.text for p in masked.paragraphs)
    assert "张三" not in text
    assert "ZS" in text


def test_doc_missing_libreoffice_yields_failed_with_hint(tmp_path, redact_fn):
    src = tmp_path / "旧文书.doc"
    src.write_bytes(b"\xd0\xcf\x11\xe0 legacy")

    def failing_convert(source: Path, out_dir: Path) -> tuple[bool, str]:
        return False, "缺少 LibreOffice，无法解析 .doc"

    out = deidentify.make_masked_copy(
        src, tmp_path / "out", "旧文书.doc", redact_fn=redact_fn, convert_fn=failing_convert
    )
    assert out.status == deidentify.STATUS_FAILED
    assert "LibreOffice" in out.error


def test_text_file_is_masked(tmp_path, redact_fn):
    src = tmp_path / "记录.txt"
    src.write_text(f"电话 {PHONE}", encoding="utf-8")
    out = deidentify.make_masked_copy(src, tmp_path / "out", "记录.txt", redact_fn=redact_fn)
    assert out.ok
    assert PHONE not in out.path.read_text(encoding="utf-8")


def test_missing_source_returns_failed(tmp_path, redact_fn):
    out = deidentify.make_masked_copy(tmp_path / "没有.docx", tmp_path / "out", "没有.docx", redact_fn=redact_fn)
    assert out.status == deidentify.STATUS_FAILED
    assert "不存在" in out.error


def test_unsupported_suffix_returns_failed(tmp_path, redact_fn):
    src = tmp_path / "数据.xlsx"
    src.write_bytes(b"PK\x03\x04")
    out = deidentify.make_masked_copy(src, tmp_path / "out", "数据.xlsx", redact_fn=redact_fn)
    assert out.status == deidentify.STATUS_FAILED
    assert "暂不支持" in out.error


def test_redact_fn_exception_is_caught(tmp_path):
    src = make_docx(tmp_path / "起诉状.docx", ["正文"])

    def boom(_text: str):
        raise RuntimeError("规则炸了")

    out = deidentify.make_masked_copy(src, tmp_path / "out", "起诉状.docx", redact_fn=boom)
    assert out.status == deidentify.STATUS_FAILED
    assert "脱敏替换失败" in out.error, f"失败原因必须指向脱敏本身，而不是写回：{out.error}"


def test_default_rules_drive_real_masking(tmp_path):
    """不注入 redact_fn 时按当前规则文档脱敏——确保默认链路真的是脱敏而不是复制。"""
    src = make_docx(tmp_path / "起诉状.docx", [f"原告：张三，身份证号 {ID_CARD}。"])
    out = deidentify.make_masked_copy(src, tmp_path / "out", "起诉状.docx")

    assert out.ok, out.error
    import docx

    text = "\n".join(p.text for p in docx.Document(str(out.path)).paragraphs)
    assert ID_CARD not in text
    assert "张三" not in text


def test_parse_rules_fixture_is_valid():
    """守住测试自身的规则文档，别让写错的规则悄悄变成"什么都没替换"。"""
    parsed = parse_rules(DOC)
    assert not parsed.errors, parsed.errors
    assert len(parsed.rules) >= 3
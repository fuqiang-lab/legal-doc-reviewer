"""附件抽取测试：在 tmp_path 里真实构造 docx / pdf / png，并用假 convert_fn 覆盖 .doc 两条路径。"""

from __future__ import annotations

from pathlib import Path

import pytest

from app.services import extract
from app.services.extract import (
    STATUS_EMPTY,
    STATUS_FAILED,
    STATUS_OK,
    STATUS_SKIPPED,
    extract_attachment,
)

DOC_TEXT = "民事起诉状\n原告：张三\n被告：李四\n诉讼请求：判令被告支付货款人民币 12 万元。"
PDF_TEXT = "本院认为，被告应当按照合同约定履行付款义务。判决如下：被告于本判决生效之日起十日内支付货款。"


# --------------------------------------------------------------------------- #
# 构造样本
# --------------------------------------------------------------------------- #
@pytest.fixture()
def docx_file(tmp_path: Path) -> Path:
    import docx

    document = docx.Document()
    document.add_paragraph(DOC_TEXT.splitlines()[0])
    document.add_paragraph(DOC_TEXT.splitlines()[1])
    table = document.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "标的额"
    table.cell(0, 1).text = "120000 元"
    table.cell(1, 0).text = "案由"
    table.cell(1, 1).text = "买卖合同纠纷"
    path = tmp_path / "起诉状.docx"
    document.save(str(path))
    return path


@pytest.fixture()
def pdf_file(tmp_path: Path) -> Path:
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), "Civil judgment text", fontsize=12)
    # 用内置字体写中文会缺字形，这里改为写入可抽取的拉丁文本 + 说明
    page.insert_text((72, 130), PDF_TEXT, fontsize=10, fontname="china-s")
    path = tmp_path / "判决书.pdf"
    doc.save(str(path))
    doc.close()
    return path


@pytest.fixture()
def png_file(tmp_path: Path) -> Path:
    from PIL import Image

    path = tmp_path / "证据照片.png"
    Image.new("RGB", (64, 48), "white").save(str(path))
    return path


# --------------------------------------------------------------------------- #
# docx
# --------------------------------------------------------------------------- #
def test_docx_extract_includes_paragraphs_and_tables(docx_file: Path):
    outcome = extract_attachment(docx_file, "起诉状.docx")
    assert outcome.status == STATUS_OK
    assert "民事起诉状" in outcome.text
    assert "120000 元" in outcome.text, "表格内容必须抽取"
    assert "买卖合同纠纷" in outcome.text
    assert outcome.char_count == len(outcome.text)
    assert "wordprocessingml" in outcome.mime


def test_empty_docx_reports_empty(tmp_path: Path):
    import docx

    document = docx.Document()
    path = tmp_path / "空白.docx"
    document.save(str(path))
    outcome = extract_attachment(path)
    assert outcome.status == STATUS_EMPTY
    assert outcome.error, "空内容必须给出原因（不静默丢数据）"


def test_corrupt_docx_reports_failed(tmp_path: Path):
    path = tmp_path / "损坏.docx"
    path.write_bytes(b"not a real docx")
    outcome = extract_attachment(path)
    assert outcome.status == STATUS_FAILED
    assert "docx" in outcome.error


# --------------------------------------------------------------------------- #
# pdf
# --------------------------------------------------------------------------- #
def test_pdf_extract_has_pages_and_text(pdf_file: Path):
    outcome = extract_attachment(pdf_file, "判决书.pdf")
    assert outcome.status == STATUS_OK
    assert outcome.page_count >= 1
    assert "Civil judgment text" in outcome.text


def test_scanned_pdf_without_text_layer_is_empty(tmp_path: Path):
    import pymupdf

    doc = pymupdf.open()
    doc.new_page()  # 空白页，无文字层
    path = tmp_path / "扫描件.pdf"
    doc.save(str(path))
    doc.close()
    outcome = extract_attachment(path)
    assert outcome.status in (STATUS_EMPTY, STATUS_FAILED)
    assert outcome.error


def test_corrupt_pdf_reports_failed(tmp_path: Path):
    path = tmp_path / "坏.pdf"
    path.write_bytes(b"%PDF-1.4 broken")
    outcome = extract_attachment(path)
    assert outcome.status == STATUS_FAILED
    assert outcome.error


# --------------------------------------------------------------------------- #
# 图片
# --------------------------------------------------------------------------- #
def test_image_is_skipped_with_reason(png_file: Path):
    outcome = extract_attachment(png_file, "证据照片.png")
    assert outcome.status == STATUS_SKIPPED, "纯文本模型下图片应 skipped 而不是假装解析"
    assert "文字层" in outcome.error, "必须说明为什么没有文字"
    assert outcome.char_count == 0


def test_corrupt_image_reports_failed(tmp_path: Path):
    path = tmp_path / "坏图.png"
    path.write_bytes(b"\x89PNG\r\n\x1a\n garbage")
    outcome = extract_attachment(path)
    assert outcome.status == STATUS_FAILED
    assert outcome.error


# --------------------------------------------------------------------------- #
# .doc（LibreOffice 降级，验收 A9）
# --------------------------------------------------------------------------- #
def test_doc_without_libreoffice_fails_with_hint(tmp_path: Path):
    path = tmp_path / "旧文书.doc"
    path.write_bytes(b"\xd0\xcf\x11\xe0 fake doc")
    # soffice_path="" 表示"本机没有 LibreOffice"
    outcome = extract_attachment(path, "旧文书.doc", soffice_path="")
    assert outcome.status == STATUS_FAILED
    assert "LibreOffice" in outcome.error
    assert "winget" in outcome.error


def test_doc_with_fake_converter_succeeds(tmp_path: Path):
    import docx

    path = tmp_path / "旧文书.doc"
    path.write_bytes(b"\xd0\xcf\x11\xe0 fake doc")

    def fake_convert(src: Path, out_dir: Path) -> tuple[bool, str]:
        document = docx.Document()
        document.add_paragraph("转换后的 Word 内容：被告应支付违约金。")
        document.save(str(out_dir / (src.stem + ".docx")))
        return True, ""

    outcome = extract_attachment(path, "旧文书.doc", convert_fn=fake_convert, soffice_path="soffice")
    assert outcome.status == STATUS_OK
    assert "违约金" in outcome.text


def test_doc_converter_failure_is_reported(tmp_path: Path):
    path = tmp_path / "旧文书.doc"
    path.write_bytes(b"\xd0\xcf\x11\xe0 fake doc")

    def fake_convert(src: Path, out_dir: Path) -> tuple[bool, str]:
        return False, "LibreOffice 转换失败（退出码 1）：源文件损坏"

    outcome = extract_attachment(path, "旧文书.doc", convert_fn=fake_convert, soffice_path="soffice")
    assert outcome.status == STATUS_FAILED
    assert "损坏" in outcome.error


def test_doc_converter_raising_is_caught(tmp_path: Path):
    path = tmp_path / "旧文书.doc"
    path.write_bytes(b"\xd0\xcf\x11\xe0 fake doc")

    def boom(src: Path, out_dir: Path) -> tuple[bool, str]:
        raise RuntimeError("boom")

    outcome = extract_attachment(path, "旧文书.doc", convert_fn=boom, soffice_path="soffice")
    assert outcome.status == STATUS_FAILED
    assert "boom" in outcome.error


# --------------------------------------------------------------------------- #
# 通用
# --------------------------------------------------------------------------- #
def test_zero_byte_file_failed(tmp_path: Path):
    path = tmp_path / "空.pdf"
    path.write_bytes(b"")
    outcome = extract_attachment(path)
    assert outcome.status == STATUS_FAILED
    assert "0 字节" in outcome.error


def test_missing_file_failed(tmp_path: Path):
    outcome = extract_attachment(tmp_path / "不存在.docx")
    assert outcome.status == STATUS_FAILED
    assert "不存在" in outcome.error


def test_unsupported_extension_failed(tmp_path: Path):
    path = tmp_path / "表格.xlsx"
    path.write_bytes(b"whatever")
    outcome = extract_attachment(path)
    assert outcome.status == STATUS_FAILED
    assert "不支持" in outcome.error


def test_is_supported_and_is_image_helpers():
    assert extract.is_supported("a.docx")
    assert extract.is_supported("a.doc")
    assert extract.is_supported("a.PDF")
    assert extract.is_supported("a.jpeg")
    assert not extract.is_supported("a.txt")
    assert extract.is_image(Path("a.png"))
    assert not extract.is_image(Path("a.pdf"))


def test_find_soffice_returns_none_or_path():
    found = extract.find_soffice()
    assert found is None or Path(found).exists()
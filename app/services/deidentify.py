"""附件脱敏副本：把上传原件另存一份**可对外提交**的脱敏版。

为什么需要（双通道设计，见 DEVELOPMENT_PLAN 2.1）：

* 分析通道：本地模型可以读原文，三步报告直接给用户看真实姓名/证件号；
* 交付通道：用户要把材料交给**云端模型 / 在线 Agent** 进一步处理，那一步必须是脱敏件。

因此本模块不参与分析，只做「原件 → 脱敏副本」的转换（docx / pdf / 图片 / txt），
与 ``redact.py`` 共用同一套规则文档，保证两处脱敏口径一致。

约束：
* **不抛异常**：任何失败都返回 :class:`DeidentifyOutcome` 并带可读原因，
  由调用方写进 ``Attachment.masked_error`` 留痕（AGENTS.md 第 4 条）。
* 可注入：``redact_fn`` 默认就是 ``redact.redact_text``，测试可整体替换；
  ``convert_fn`` / ``soffice_path`` 与 ``extract.py`` 共用注入点，测试离线可跑。
* 图片不做 OCR（项目不做 OCR）：图片只能「原样复制并标注」或「跳过并留痕」，
  绝不假装图片已被脱敏。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from app.services import redact as redact_mod
from app.services.extract import (
    convert_with_soffice,
    guess_mime,
    is_image,
)

STATUS_OK = "ok"
STATUS_SKIPPED = "skipped"
STATUS_FAILED = "failed"

# 脱敏副本文件名后缀：原件 `起诉状.docx` → `起诉状.masked.docx`
MASKED_MARK = ".masked"

# 图片无法在「不引入 OCR」的前提下脱敏；生成副本时在文件名上打标记，避免被误用
IMAGE_MASKED_NOTE = "图片无法自动脱敏（未接入 OCR），提交云端前请人工遮挡或转文字"

# 用于判断文本类文件（.txt 等）是否可以安全解码
TEXT_ENCODINGS = ("utf-8", "gbk", "utf-16")

RedactFn = Callable[[str], tuple[str, int]]


@dataclass(frozen=True)
class DeidentifyOutcome:
    """一次脱敏副本生成的结果。``path`` 为空表示没有产物。"""

    status: str
    path: Path | None = None
    error: str = ""
    # 实际替换处数（仅文本类文件能统计）
    replaced: int = 0

    @property
    def ok(self) -> bool:
        return self.status == STATUS_OK and self.path is not None


def default_redact_fn(document=None) -> RedactFn:
    """按当前规则文档构造脱敏函数，返回 ``(脱敏后文本, 替换处数)``。"""

    def _run(text: str) -> tuple[str, int]:
        result = redact_mod.redact(text, document)
        return result.text, result.hit_count

    return _run


def masked_name(filename: str) -> str:
    """``起诉状.docx`` → ``起诉状.masked.docx``（保留扩展名，便于直接打开）。"""
    path = Path(filename or "未命名")
    stem = path.stem or "未命名"
    return f"{stem}{MASKED_MARK}{path.suffix}"


def _target(base: Path, filename: str) -> Path:
    """脱敏副本落盘位置：与原件同目录（同一次任务的归档不分离）。"""
    base.mkdir(parents=True, exist_ok=True)
    return base / masked_name(filename)


# --------------------------------------------------------------------------- #
# 各格式
# --------------------------------------------------------------------------- #
def _mask_docx(src: Path, dst: Path, redact_fn: RedactFn) -> DeidentifyOutcome:
    """逐段落、逐表格单元格替换后另存为新 docx，原文件不动。

    docx 的 run 级结构会被破坏（一个句子可能被拆成多个 run），但**内容正确性**
    优先于格式：本副本是交给云端模型的输入，不是对外发布的正式文书。
    """
    try:
        import docx
    except ImportError:
        return DeidentifyOutcome(STATUS_FAILED, error="缺少 python-docx，无法生成 docx 脱敏副本")

    try:
        document = docx.Document(str(src))
    except Exception as exc:  # noqa: BLE001 - 损坏文件必须降级而不是崩溃
        return DeidentifyOutcome(
            STATUS_FAILED, error=f"docx 打开失败：{type(exc).__name__}: {exc}"
        )

    replaced = 0

    def rewrite(paragraph) -> None:
        nonlocal replaced
        original = paragraph.text or ""
        if not original.strip():
            return
        masked, count = redact_fn(original)
        if masked == original:
            return
        replaced += count
        # 清空原有 run 后写回整段：只丢字符级样式，不丢内容
        for run in list(paragraph.runs):
            run.text = ""
        if paragraph.runs:
            paragraph.runs[0].text = masked
        else:
            paragraph.add_run(masked)

    try:
        # 正文段落
        for paragraph in document.paragraphs:
            rewrite(paragraph)
        # 表格：法律文书的关键信息常在表格里，必须逐格处理
        for table in document.tables:
            for row in table.rows:
                for cell in row.cells:
                    for paragraph in cell.paragraphs:
                        rewrite(paragraph)
        # 页眉页脚（往往含公司名、案号）
        for section in document.sections:
            for container in (section.header, section.footer):
                if container is None:
                    continue
                for paragraph in container.paragraphs:
                    rewrite(paragraph)
    except Exception as exc:  # noqa: BLE001 - 脱敏本身出错要单独报，不能混成"写回失败"
        return DeidentifyOutcome(
            STATUS_FAILED, error=f"脱敏替换失败：{type(exc).__name__}: {exc}"
        )

    try:
        document.save(str(dst))
    except Exception as exc:  # noqa: BLE001
        return DeidentifyOutcome(
            STATUS_FAILED, error=f"docx 写回失败：{type(exc).__name__}: {exc}"
        )

    return DeidentifyOutcome(STATUS_OK, path=dst, replaced=replaced)


def _mask_pdf(src: Path, dst: Path, redact_fn: RedactFn) -> DeidentifyOutcome:
    """在原 PDF 上做「覆盖 + 文本替换」。

    思路：对每页每个命中串所在矩形画黑块，再用 PyMuPDF 的 redaction 抹掉底层文字，
    这样**文字层也不残留**（否则云端模型读到的仍是原文）。
    """
    try:
        import pymupdf
    except ImportError:
        return DeidentifyOutcome(STATUS_FAILED, error="缺少 PyMuPDF，无法生成 PDF 脱敏副本")

    try:
        doc = pymupdf.open(str(src))
    except Exception as exc:  # noqa: BLE001
        return DeidentifyOutcome(
            STATUS_FAILED, error=f"PDF 打开失败：{type(exc).__name__}: {exc}"
        )

    replaced = 0
    try:
        for page in doc:
            words = page.get_text("words")  # x0, y0, x1, y1, word, ...
            for x0, y0, x1, y1, word, *_rest in words:
                masked, count = redact_fn(word)
                if masked == word:
                    continue
                replaced += count
                rect = pymupdf.Rect(x0, y0, x1, y1)
                page.add_redact_annot(rect, fill=(0, 0, 0))
            page.apply_redactions()
        doc.save(str(dst), garbage=3, deflate=True)
    except Exception as exc:  # noqa: BLE001
        return DeidentifyOutcome(
            STATUS_FAILED, error=f"PDF 脱敏失败：{type(exc).__name__}: {exc}"
        )
    finally:
        doc.close()

    return DeidentifyOutcome(STATUS_OK, path=dst, replaced=replaced)


def _mask_text_file(src: Path, dst: Path, redact_fn: RedactFn) -> DeidentifyOutcome:
    """纯文本类文件（.txt/.md/.csv 等）直接替换后另存 UTF-8。"""
    raw = src.read_bytes()
    text = None
    for encoding in TEXT_ENCODINGS:
        try:
            text = raw.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    if text is None:
        return DeidentifyOutcome(
            STATUS_FAILED, error="文本文件编码无法识别（尝试过 utf-8 / gbk / utf-16）"
        )
    masked, count = redact_fn(text)
    dst.write_text(masked, encoding="utf-8")
    return DeidentifyOutcome(STATUS_OK, path=dst, replaced=count)


def _copy_image(src: Path, dst: Path) -> DeidentifyOutcome:
    """图片：不做 OCR 就无法脱敏，这里**原样复制**但在调用方留痕说明。"""
    import shutil

    try:
        shutil.copyfile(src, dst)
    except OSError as exc:
        return DeidentifyOutcome(STATUS_FAILED, error=f"图片复制失败：{exc}")
    return DeidentifyOutcome(STATUS_SKIPPED, path=dst, error=IMAGE_MASKED_NOTE)


def _mask_doc(
    src: Path, dst: Path, redact_fn: RedactFn, convert_fn=None, soffice_path: str | None = None
) -> DeidentifyOutcome:
    """老式 .doc：先转 docx（与抽取共用 LibreOffice 注入点），再走 docx 逻辑。"""
    import tempfile

    conv = convert_fn or (lambda s, d: convert_with_soffice(s, d, soffice_path))
    with tempfile.TemporaryDirectory(prefix="ldr-mask-") as tmp:
        out_dir = Path(tmp)
        try:
            ok, err = conv(src, out_dir)
        except Exception as exc:  # noqa: BLE001
            return DeidentifyOutcome(
                STATUS_FAILED, error=f"转换器异常：{type(exc).__name__}: {exc}"
            )
        if not ok:
            return DeidentifyOutcome(
                STATUS_FAILED, error=err or "LibreOffice 转换失败，无法生成 .doc 脱敏副本"
            )
        produced = out_dir / (src.stem + ".docx")
        if not produced.exists():
            return DeidentifyOutcome(STATUS_FAILED, error="转换成功但未生成 docx 文件")
        outcome = _mask_docx(produced, dst, redact_fn)

    if outcome.status != STATUS_OK:
        return outcome
    # .doc 的副本仍是 docx 内容：文件名保留 .docx，避免用 .doc 扩展名打开失败
    return DeidentifyOutcome(STATUS_OK, path=outcome.path, replaced=outcome.replaced)


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def make_masked_copy(
    src: Path,
    out_dir: Path,
    filename: str,
    *,
    redact_fn: RedactFn | None = None,
    convert_fn=None,
    soffice_path: str | None = None,
) -> DeidentifyOutcome:
    """生成脱敏副本。永不抛异常；失败一律返回带原因的结果。

    ``filename`` 用**用户上传时的原始文件名**（决定扩展名与输出名），
    ``src`` 是落盘路径（可能已被重命名去重）。
    """
    src = Path(src)
    display = filename or src.name
    suffix = (Path(display).suffix or src.suffix).lower()

    if not src.exists():
        return DeidentifyOutcome(STATUS_FAILED, error="原件不存在，无法生成脱敏副本")

    run = redact_fn or default_redact_fn()
    dst = _target(Path(out_dir), display)

    try:
        if suffix == ".docx":
            return _mask_docx(src, dst, run)
        if suffix == ".pdf":
            return _mask_pdf(src, dst, run)
        if suffix == ".doc":
            return _mask_doc(src, dst, run, convert_fn, soffice_path)
        if is_image(src) or suffix in {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"}:
            return _copy_image(src, dst)
        if suffix in {".txt", ".md", ".csv"}:
            return _mask_text_file(src, dst, run)
        return DeidentifyOutcome(
            STATUS_FAILED, error=f"暂不支持为该类型生成脱敏副本：{suffix or '无扩展名'}"
        )
    except Exception as exc:  # noqa: BLE001 - 兜底：任何意外都要变成留痕结果
        return DeidentifyOutcome(
            STATUS_FAILED, error=f"生成脱敏副本时发生未预期错误：{type(exc).__name__}: {exc}"
        )


def masked_media_type(path: Path) -> str:
    """脱敏副本下载时的 Content-Type（.doc 的副本实际是 docx）。"""
    return guess_mime(path)
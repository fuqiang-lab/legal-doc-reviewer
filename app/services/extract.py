"""附件文本抽取：docx / pdf / 图片 / 老式 .doc。

设计约束（方案 2.4、2.5 与项目红线）：

* **任何失败都不抛给调用方**，统一返回 :class:`ExtractOutcome`，状态取值
  ``ok`` / ``empty`` / ``failed`` / ``skipped``，由上层落库留痕（不静默丢数据）。
* OCR **不做**：图片交给多模态模型，本模块只负责"这张图能不能打开"。
* ``.doc`` 只走 LibreOffice，缺失即 ``failed``，任务继续（验收 A9）。
* 外部 IO 可注入：``convert_fn``（.doc 转换）、``soffice_path``（探测结果）都可传假实现，
  保证单测离线、不依赖本机是否装了 LibreOffice。
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from app import settings

STATUS_OK = "ok"
STATUS_EMPTY = "empty"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"

DOCX_EXTS = {".docx"}
DOC_EXTS = {".doc"}
PDF_EXTS = {".pdf"}
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".tif", ".tiff"}

# PDF 抽取文本少于该字数视为扫描件/无文字层
PDF_TEXT_MIN_CHARS = 10

ConvertFn = Callable[[Path, Path], tuple[bool, str]]


@dataclass(frozen=True)
class ExtractOutcome:
    """一次抽取的结果。``text`` 为**未脱敏**原文，调用方必须在入库前脱敏。"""

    status: str
    text: str = ""
    page_count: int = 0
    char_count: int = 0
    mime: str = ""
    error: str = ""

    @property
    def ok(self) -> bool:
        return self.status == STATUS_OK

    def as_dict(self) -> dict[str, object]:
        return {
            "status": self.status,
            "page_count": self.page_count,
            "char_count": self.char_count,
            "mime": self.mime,
            "error": self.error,
        }


# --------------------------------------------------------------------------- #
# MIME
# --------------------------------------------------------------------------- #
def guess_mime(path: Path) -> str:
    suffix = path.suffix.lower()
    return {
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".doc": "application/msword",
        ".pdf": "application/pdf",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".bmp": "image/bmp",
        ".gif": "image/gif",
        ".tif": "image/tiff",
        ".tiff": "image/tiff",
    }.get(suffix, "application/octet-stream")


def is_image(path: Path) -> bool:
    return path.suffix.lower() in IMAGE_EXTS


def is_supported(filename: str) -> bool:
    return Path(filename).suffix.lower() in (DOCX_EXTS | DOC_EXTS | PDF_EXTS | IMAGE_EXTS)


# --------------------------------------------------------------------------- #
# LibreOffice
# --------------------------------------------------------------------------- #
def find_soffice() -> str | None:
    """探测 LibreOffice 可执行文件；找不到返回 None（对应验收 A9 的降级路径）。"""
    for name in settings.SOFFICE_NAMES:
        found = shutil.which(name)
        if found:
            return found
    # Windows 默认安装位置兜底
    for candidate in (
        Path(r"C:\Program Files\LibreOffice\program\soffice.exe"),
        Path(r"C:\Program Files (x86)\LibreOffice\program\soffice.exe"),
    ):
        if candidate.exists():
            return str(candidate)
    return None


def convert_with_soffice(src: Path, dst_dir: Path, soffice: str | None = None) -> tuple[bool, str]:
    """真实 LibreOffice 转换实现（阻塞子进程，勿在事件循环里调用）。

    用独立的 ``-env:UserInstallation`` profile，避免与其他实例抢锁，
    也避免中文路径引发编码问题。
    """
    exe = soffice or find_soffice()
    if not exe:
        return False, settings.SOFFICE_MISSING_HINT

    profile = Path(tempfile.mkdtemp(prefix="ldr-soffice-"))
    cmd = [
        exe,
        f"-env:UserInstallation={profile.as_uri()}",
        "--headless",
        "--norestore",
        "--convert-to",
        "docx",
        "--outdir",
        str(dst_dir),
        str(src),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, timeout=120)
    except subprocess.TimeoutExpired:
        return False, "LibreOffice 转换超时（120 秒）"
    except OSError as exc:
        return False, f"LibreOffice 启动失败：{exc}"
    finally:
        shutil.rmtree(profile, ignore_errors=True)

    produced = dst_dir / (src.stem + ".docx")
    if produced.exists() and produced.stat().st_size > 0:
        return True, ""
    detail = (proc.stderr or b"").decode("utf-8", "replace").strip()[:500]
    return False, f"LibreOffice 转换失败（退出码 {proc.returncode}）{('：' + detail) if detail else ''}"


# --------------------------------------------------------------------------- #
# 各格式抽取
# --------------------------------------------------------------------------- #
def _extract_docx(path: Path) -> ExtractOutcome:
    try:
        import docx
    except ImportError:
        return ExtractOutcome(STATUS_FAILED, mime=guess_mime(path), error="缺少 python-docx，无法解析 .docx")

    try:
        document = docx.Document(str(path))
    except Exception as exc:  # noqa: BLE001 - 损坏文件必须降级而不是崩溃
        return ExtractOutcome(
            STATUS_FAILED, mime=guess_mime(path), error=f"docx 打开失败：{type(exc).__name__}: {exc}"
        )

    parts: list[str] = []
    for para in document.paragraphs:
        if para.text and para.text.strip():
            parts.append(para.text.strip())
    # 表格是法律文书的关键内容，必须抽取
    for table in document.tables:
        for row in table.rows:
            cells = [c.text.strip() for c in row.cells]
            if any(cells):
                parts.append(" | ".join(cells))

    text = "\n".join(parts)
    if not text.strip():
        return ExtractOutcome(STATUS_EMPTY, mime=guess_mime(path), error="docx 中未解析出任何文字")
    return ExtractOutcome(STATUS_OK, text=text, page_count=0, char_count=len(text), mime=guess_mime(path))


def _extract_pdf(path: Path) -> ExtractOutcome:
    try:
        import pymupdf
    except ImportError:
        return ExtractOutcome(STATUS_FAILED, mime=guess_mime(path), error="缺少 PyMuPDF，无法解析 PDF")

    try:
        doc = pymupdf.open(str(path))
    except Exception as exc:  # noqa: BLE001
        return ExtractOutcome(
            STATUS_FAILED, mime=guess_mime(path), error=f"PDF 打开失败：{type(exc).__name__}: {exc}"
        )

    try:
        if getattr(doc, "needs_pass", False):
            return ExtractOutcome(STATUS_FAILED, mime=guess_mime(path), error="PDF 已加密，需要密码")
        pages: list[str] = []
        for page in doc:
            pages.append(page.get_text("text") or "")
        page_count = doc.page_count
    except Exception as exc:  # noqa: BLE001
        return ExtractOutcome(
            STATUS_FAILED, mime=guess_mime(path), error=f"PDF 抽取失败：{type(exc).__name__}: {exc}"
        )
    finally:
        doc.close()

    text = "\n".join(pages).strip()
    if len(text) < PDF_TEXT_MIN_CHARS:
        return ExtractOutcome(
            STATUS_EMPTY,
            page_count=page_count,
            char_count=len(text),
            mime=guess_mime(path),
            error="PDF 无可提取文字（疑似扫描件），如需分析请改用多模态模型或先做 OCR",
        )
    return ExtractOutcome(
        STATUS_OK, text=text, page_count=page_count, char_count=len(text), mime=guess_mime(path)
    )


def _extract_image(path: Path) -> ExtractOutcome:
    """图片本身不抽取文字，只校验可打开；是否参与分析由 pipeline 按模型类型决定。"""
    try:
        from PIL import Image
    except ImportError:
        return ExtractOutcome(STATUS_FAILED, mime=guess_mime(path), error="缺少 Pillow，无法读取图片")

    try:
        with Image.open(str(path)) as img:
            img.verify()
        with Image.open(str(path)) as img:
            width, height = img.size
            fmt = img.format or ""
    except Exception as exc:  # noqa: BLE001
        return ExtractOutcome(
            STATUS_FAILED, mime=guess_mime(path), error=f"图片无法打开：{type(exc).__name__}: {exc}"
        )

    return ExtractOutcome(
        STATUS_SKIPPED,
        mime=guess_mime(path),
        error=f"图片（{width}×{height} {fmt}）不含可抽取文字层，将由模型直接看图分析",
    )


def _extract_doc(path: Path, convert_fn: ConvertFn, soffice_path: str | None) -> ExtractOutcome:
    """老式 .doc：先转 docx 再走 python-docx。缺 LibreOffice 时 failed，任务继续。"""
    exe = soffice_path if soffice_path is not None else find_soffice()
    if not exe:
        return ExtractOutcome(STATUS_FAILED, mime=guess_mime(path), error=settings.SOFFICE_MISSING_HINT)

    with tempfile.TemporaryDirectory(prefix="ldr-doc-") as tmp:
        out_dir = Path(tmp)
        try:
            ok, err = convert_fn(path, out_dir)
        except Exception as exc:  # noqa: BLE001 - 转换器异常也要降级
            return ExtractOutcome(
                STATUS_FAILED, mime=guess_mime(path), error=f"转换器异常：{type(exc).__name__}: {exc}"
            )
        if not ok:
            return ExtractOutcome(
                STATUS_FAILED, mime=guess_mime(path), error=err or "LibreOffice 转换失败"
            )
        produced = out_dir / (path.stem + ".docx")
        if not produced.exists():
            return ExtractOutcome(
                STATUS_FAILED, mime=guess_mime(path), error="转换成功但未生成 docx 文件"
            )
        outcome = _extract_docx(produced)
        if outcome.status == STATUS_OK:
            return ExtractOutcome(
                STATUS_OK,
                text=outcome.text,
                page_count=outcome.page_count,
                char_count=outcome.char_count,
                mime=guess_mime(path),
            )
        return ExtractOutcome(outcome.status, mime=guess_mime(path), error=outcome.error)


# --------------------------------------------------------------------------- #
# 入口
# --------------------------------------------------------------------------- #
def extract_attachment(
    path: Path,
    filename: str | None = None,
    *,
    convert_fn: ConvertFn | None = None,
    soffice_path: str | None = None,
) -> ExtractOutcome:
    """按扩展名分派抽取。永不抛异常。"""
    path = Path(path)
    display = filename or path.name
    suffix = Path(display).suffix.lower() or path.suffix.lower()
    mime = guess_mime(Path(f"x{suffix or path.suffix.lower()}"))

    if not path.exists():
        return ExtractOutcome(STATUS_FAILED, mime=mime, error="文件不存在")
    try:
        size = path.stat().st_size
    except OSError as exc:
        return ExtractOutcome(STATUS_FAILED, mime=mime, error=f"无法读取文件信息：{exc}")
    if size == 0:
        return ExtractOutcome(STATUS_FAILED, mime=mime, error="文件为空（0 字节）")

    conv = convert_fn or (lambda src, dst: convert_with_soffice(src, dst, soffice_path))

    try:
        if suffix in DOCX_EXTS:
            outcome = _extract_docx(path)
        elif suffix in PDF_EXTS:
            outcome = _extract_pdf(path)
        elif suffix in IMAGE_EXTS:
            outcome = _extract_image(path)
        elif suffix in DOC_EXTS:
            outcome = _extract_doc(path, conv, soffice_path)
        else:
            return ExtractOutcome(
                STATUS_FAILED, mime=mime, error=f"不支持的文件类型：{suffix or '无扩展名'}"
            )
    except Exception as exc:  # noqa: BLE001 - 兜底，任何意外都转成 failed 留痕
        return ExtractOutcome(
            STATUS_FAILED, mime=mime, error=f"抽取时发生未预期错误：{type(exc).__name__}: {exc}"
        )

    # 统一用真实扩展名对应的 mime
    return ExtractOutcome(
        status=outcome.status,
        text=outcome.text,
        page_count=outcome.page_count,
        char_count=outcome.char_count or len(outcome.text),
        mime=outcome.mime or mime,
        error=outcome.error,
    )
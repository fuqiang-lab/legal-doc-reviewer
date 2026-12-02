"""把扫描件 PDF 拆成逐页 PNG，供本系统按图片（多模态）方式分析。

背景：``.pdf`` 走的是文本抽取路径，扫描件没有文字层时只会得到
``extract_status=empty``（提示"疑似扫描件"），附件不会参与分析。
把每一页渲染成 PNG 再上传，则以图片附件进入第一阶段请求，由多模态模型直接看图。

用法（容器内，PNG 默认写到 data/temp/pages/，宿主可直接看到）：
    docker compose exec -T legal-doc-reviewer \\
        python scripts/pdf_pages_to_png.py "/app/data/attachments/1/xxx.pdf" --out /app/data/temp/pages --dpi 150

批量上传（宿主侧）：
    页数 ≤ 9 时可一次全选上传；超过则分批提交成多个任务。
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="扫描件 PDF → 逐页 PNG")
    parser.add_argument("pdf", help="PDF 文件路径")
    parser.add_argument("--out", default="", help="输出目录（默认与 PDF 同级的 pages/）")
    parser.add_argument("--dpi", type=int, default=150, help="渲染分辨率，默认 150（约 1240×1750）")
    args = parser.parse_args(argv)

    import pymupdf  # 与 app/services/extract.py 一致：用 pymupdf，不用已弃用的 fitz

    src = Path(args.pdf)
    if not src.exists():
        print(f"文件不存在：{src}", file=sys.stderr)
        return 2

    out_dir = Path(args.out) if args.out else src.parent / "pages"
    out_dir.mkdir(parents=True, exist_ok=True)

    doc = pymupdf.open(str(src))
    try:
        if getattr(doc, "needs_pass", False):
            print("PDF 已加密，需要密码，无法渲染", file=sys.stderr)
            return 3
        text_chars = sum(len(p.get_text("text") or "") for p in doc)
        print(f"页数 {doc.page_count}，可抽取文字 {text_chars} 字"
              f"{'（无文字层，按图片路径处理）' if text_chars < 10 else '（有文字层，直接上传 PDF 即可）'}")
        stems: list[Path] = []
        for idx, page in enumerate(doc, 1):
            target = out_dir / f"{src.stem}_第{idx}页.png"
            page.get_pixmap(dpi=args.dpi).save(target)
            stems.append(target)
            print(f"  {target}  {target.stat().st_size} 字节")
    finally:
        doc.close()

    print(f"共生成 {len(stems)} 张页图，目录：{out_dir}")
    if len(stems) > 9:
        print("提示：单任务最多 10 个文件，请分批提交。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

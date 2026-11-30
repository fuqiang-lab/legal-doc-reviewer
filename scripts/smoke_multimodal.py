"""真实模型多模态冒烟：验证 model_type=multimodal 时图片确实进入请求并使用。

用法：
    python scripts/smoke_multimodal.py [--url URL] [--model NAME]

生成一张含中文的图片（PDF 渲染或 PIL 绘制），配置 model_type=multimodal，
断言：
1. 图片附件状态为 skipped（不抽取文字）；
2. 请求体里含 image_url 的 base64 data URL；
3. 模型在摘要里能描述图片内容（说明图片确实被"看到"了）。
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except (AttributeError, ValueError):
        pass

DEFAULT_URL = "http://fq-dgx-01:8888/v1"
DEFAULT_MODEL = "deepseek-v4.1-flash"

# 图片上会画一个明显的、不可从其他附件推断的标记
IMAGE_MARKER_TEXT = "补签日期 2024-05-20"
IMAGE_MARKER_EXPECT = "2024-05-20"


def build_text_image(path: Path) -> None:
    """用 PyMuPDF 生成含中文的图片（内置 fonts 支持中文），再导出 PNG。"""
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page(width=595, height=420)
    lines = [
        "还款协议补充确认书",
        "",
        "本人确认：尚欠张三货款人民币 120000 元。",
        "承诺于 2024 年 12 月 31 日前一次性付清。",
        "",
        "补签日期 2024-05-20",
        "签署人：李四",
    ]
    y = 70
    for line in lines:
        page.insert_text((60, y), line, fontsize=14, fontname="china-s")
        y += 32
    pix = page.get_pixmap(dpi=150)
    pix.save(str(path))
    doc.close()


def main() -> int:  # noqa: PLR0915
    parser = argparse.ArgumentParser(description="真实模型多模态冒烟")
    parser.add_argument("--url", default=DEFAULT_URL)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--api-key", default=os.environ.get("DGX_CLUSTER_API_KEY", ""))
    args = parser.parse_args()

    data_dir = Path(tempfile.mkdtemp(prefix="ldr-mm-smoke-"))
    os.environ["LDR_DATA_DIR"] = str(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)

    print("=" * 74)
    print(" 多模态真实冒烟")
    print("=" * 74)
    print(f"接口 {args.url} / 模型 {args.model}")
    print(f"数据目录 {data_dir}")

    from app import database, models
    from app.services import llm_client
    from app.services.pipeline import ensure_default_prompts, get_settings_row, run_pipeline

    database.init_db()
    session = database.get_session()
    ensure_default_prompts(session)
    cfg = get_settings_row(session)
    cfg.api_url = args.url
    cfg.model = args.model
    cfg.model_type = models.MODEL_TYPE_MULTIMODAL
    cfg.context_window = 262144
    cfg.max_tokens = 4096
    cfg.temperature = 0.1
    cfg.max_workers = 1
    cfg.req_timeout = 300
    session.commit()
    session.close()

    files = data_dir / "uploads"
    files.mkdir(parents=True, exist_ok=True)
    img_path = files / "还款协议.png"
    build_text_image(img_path)
    print(f"测试图片：{img_path}（{img_path.stat().st_size} 字节，含「{IMAGE_MARKER_TEXT}」）\n")

    session = database.get_session()
    task = models.Task(title="多模态冒烟：还款协议图片", status=models.TASK_PENDING, client_ip="127.0.0.1")
    session.add(task)
    session.commit()
    session.add(
        models.Attachment(
            task_id=task.id,
            filename=img_path.name,
            stored_path=str(img_path),
            size=img_path.stat().st_size,
        )
    )
    session.commit()
    task_id = task.id
    session.close()

    real_caller = llm_client.make_http_caller(args.url, args.api_key)
    captured: list[dict] = []

    def traced(messages, *, model, temperature, max_tokens, timeout):
        content = messages[-1]["content"]
        has_image = isinstance(content, list) and any(
            isinstance(p, dict) and p.get("type") == "image_url" for p in content
        )
        data_url_len = 0
        if has_image:
            for part in content:
                if isinstance(part, dict) and part.get("type") == "image_url":
                    data_url_len = len(part["image_url"]["url"])
        captured.append({"has_image": has_image, "data_url_len": data_url_len})
        started = time.monotonic()
        result = real_caller(
            messages, model=model, temperature=temperature, max_tokens=max_tokens, timeout=timeout
        )
        print(
            f"  [{'OK' if result.ok else 'FAIL'}] has_image={has_image} "
            f"data_url={data_url_len} 字符 {time.monotonic() - started:.1f}s tokens={result.total_tokens}"
        )
        if not result.ok:
            print("        错误：" + result.error[:300])
        return result

    print("开始调用 …")
    result = run_pipeline(task_id, database.get_session, call_llm_fn=traced)

    session = database.get_session()
    task = session.get(models.Task, task_id)
    attachment = task.attachments[0]
    summary_md = next(
        (r.markdown for r in task.reports if r.stage == models.STAGE_SUMMARIZE), ""
    )
    status = attachment.extract_status
    err = attachment.extract_error
    session.close()

    print("\n" + "=" * 74)
    print(" 检查项")
    print("=" * 74)
    checks = [
        ("图片标记为 skipped（不抽取文字）", status == models.EXTRACT_SKIPPED, f"状态={status}，说明={err}"),
        ("请求体含 image_url", any(c["has_image"] for c in captured), f"{len([c for c in captured if c['has_image']])} 个请求含图片"),
        ("data URL 非空", any(c["data_url_len"] > 100 for c in captured), "base64 已内联"),
        ("三阶段成功", result.ok, result.error or "3/3"),
        ("模型读出图片上的日期", IMAGE_MARKER_EXPECT in summary_md, "摘要含 2024-05-20" if IMAGE_MARKER_EXPECT in summary_md else "摘要未提及该日期"),
    ]
    passed = 0
    for name, ok, detail in checks:
        passed += 1 if ok else 0
        print(f"  [{'PASS' if ok else 'FAIL'}] {name}：{detail}")

    print("\n" + "=" * 74)
    print(" 摘要正文（前 1200 字）")
    print("=" * 74)
    print(summary_md[:1200])

    print("\n" + "=" * 74)
    print(f"结果：{passed}/{len(checks)} 通过；数据目录 {data_dir}")
    print("=" * 74)
    database.reset_engine()
    return 0 if passed == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
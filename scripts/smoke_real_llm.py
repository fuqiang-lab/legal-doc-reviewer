"""真实模型冒烟：用 DSH 配置的本地模型（dgx-cluster）跑一次完整三阶段分析。

用法：
    python scripts/smoke_real_llm.py [--url URL] [--model NAME] [--api-key KEY] [--data-dir DIR]

默认读取 DSH 的 profile 配置（``~/.dsh/profiles/desktop/cordis.patch.yml``）里的
``dgx-cluster`` provider；环境变量 ``DGX_CLUSTER_API_KEY`` 存在时自动带上。

特点：
* 用**真实** LLM，会消耗真实 token（本机模型不花钱，但会占用算力）；
* 数据目录默认落在系统临时目录，跑完保留 30 秒并打印路径，方便你看报告与库；
* 打印每个阶段的耗时、token 用量、以及关键断言。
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

ID_CARD = "110101199003078234"
PHONE = "13812345678"


def read_dsh_endpoint() -> tuple[str | None, str | None]:
    """从 DSH profile 里读出本地模型端点与模型名（读不到就返回 None）。"""
    profile = Path(os.environ.get("USERPROFILE", Path.home())) / ".dsh" / "profiles" / "desktop" / "cordis.patch.yml"
    if not profile.exists():
        return None, None
    import re

    text = profile.read_text(encoding="utf-8", errors="replace")
    # 粗读：定位 llm-pi-ai 段里的 dgx-cluster baseURL 与其下第一个 model id
    m_url = re.search(r"dgx-cluster:.*?baseURL:\s*(\S+)", text, re.S)
    m_model = re.search(r"dgx-cluster:.*?models:\s*\n\s*-\s*id:\s*(\S+)", text, re.S)
    return (m_url.group(1) if m_url else None, m_model.group(1) if m_model else None)


def build_sample_docx(path: Path) -> None:
    import docx

    d = docx.Document()
    d.add_paragraph("民事起诉状")
    d.add_paragraph("原告：张三，男，身份证号 " + ID_CARD + "，联系电话 " + PHONE + "，")
    d.add_paragraph("住北京市朝阳区建国路88号。")
    d.add_paragraph("被告：北京华夏腾达建筑工程有限公司，统一社会信用代码 91350211M000100Y43。")
    d.add_paragraph("诉讼请求：")
    d.add_paragraph("一、判令被告支付拖欠货款人民币 120000 元；")
    d.add_paragraph("二、判令被告支付逾期付款利息（以 120000 元为基数，自 2023 年 3 月 1 日起算）；")
    d.add_paragraph("三、本案诉讼费由被告承担。")
    d.add_paragraph("事实与理由：")
    d.add_paragraph(
        "2023 年 2 月 15 日，原告与被告签订《钢筋买卖合同》，约定原告供货，"
        "被告应于收货后 30 日内付清货款。原告已于 2023 年 2 月 20 日全部交货，"
        "被告仅于 2023 年 4 月支付 30000 元，余款 120000 元经多次催告拒不支付。"
    )
    table = d.add_table(rows=3, cols=2)
    table.cell(0, 0).text = "合同签订日"
    table.cell(0, 1).text = "2023-02-15"
    table.cell(1, 0).text = "合同金额"
    table.cell(1, 1).text = "150000 元"
    table.cell(2, 0).text = "已付金额"
    table.cell(2, 1).text = "30000 元"
    d.save(str(path))


def build_sample_pdf(path: Path) -> None:
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    lines = [
        "Civil Judgment (excerpt)",
        "",
        "The plaintiff Zhang San and the defendant Beijing Huaxia Tengda",
        "Construction Engineering Co., Ltd. entered into a sales contract",
        "on 2023-02-15 for steel bars with a total price of CNY 150,000.",
        "The defendant paid CNY 30,000 on 2023-04-10 and failed to pay the",
        "remaining CNY 120,000 despite repeated demands.",
        "",
        "The court holds that the defendant breached the payment obligation.",
        "Judgment: the defendant shall pay CNY 120,000 plus interest.",
    ]
    y = 80
    for line in lines:
        page.insert_text((72, y), line, fontsize=11)
        y += 18
    doc.save(str(path))
    doc.close()


def main() -> int:  # noqa: PLR0915
    parser = argparse.ArgumentParser(description="用真实本地模型跑一次完整分析冒烟")
    parser.add_argument("--url", default=None)
    parser.add_argument("--model", default=None)
    parser.add_argument("--api-key", default=None)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--keep", action="store_true", help="保留数据目录（默认也保留）")
    args = parser.parse_args()

    dsh_url, dsh_model = read_dsh_endpoint()
    api_url = args.url or dsh_url or DEFAULT_URL
    model = args.model or dsh_model or DEFAULT_MODEL
    api_key = args.api_key or os.environ.get("DGX_CLUSTER_API_KEY", "")

    data_dir = Path(args.data_dir) if args.data_dir else Path(tempfile.mkdtemp(prefix="ldr-real-smoke-"))
    os.environ["LDR_DATA_DIR"] = str(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)

    print("=" * 74)
    print(" 真实模型冒烟")
    print("=" * 74)
    print(f"接口      : {api_url}")
    print(f"模型      : {model}")
    print(f"API Key   : {'已提供（长度 %d）' % len(api_key) if api_key else '未提供（端点免鉴权）'}")
    print(f"数据目录  : {data_dir}")

    from app import database, models
    from app.services.pipeline import ensure_default_prompts, get_settings_row, run_pipeline
    from app.services import redact as redact_mod

    database.init_db()
    session = database.get_session()
    ensure_default_prompts(session)
    cfg = get_settings_row(session)
    cfg.api_url = api_url
    cfg.model = model
    cfg.model_type = models.MODEL_TYPE_TEXT
    cfg.context_window = 262144  # 与 /v1/models 返回的 max_model_len 一致
    cfg.max_tokens = 4096
    cfg.temperature = 0.2
    cfg.max_workers = 1
    cfg.req_timeout = 300
    cfg.redact_enabled = True
    cfg.store_original = True
    if api_key:
        from app import crypto

        cfg.api_key_encrypted = crypto.encrypt(api_key)
    session.commit()
    session.close()

    # 准备样本
    files = data_dir / "uploads"
    files.mkdir(parents=True, exist_ok=True)
    docx_path = files / "起诉状.docx"
    pdf_path = files / "判决书.pdf"
    build_sample_docx(docx_path)
    build_sample_pdf(pdf_path)

    session = database.get_session()
    task = models.Task(title="真实模型冒烟：买卖合同纠纷", status=models.TASK_PENDING, client_ip="127.0.0.1")
    session.add(task)
    session.commit()
    for p in (docx_path, pdf_path):
        session.add(
            models.Attachment(
                task_id=task.id,
                filename=p.name,
                stored_path=str(p),
                size=p.stat().st_size,
            )
        )
    session.commit()
    task_id = task.id
    session.close()
    print(f"任务 ID   : {task_id}（docx + pdf）\n")

    # 请求体留证：包一层，记录真正发出的内容
    from app.services.llm_client import make_http_caller

    real_caller = make_http_caller(api_url, api_key)
    sent: list[str] = []
    timings: list[tuple[str, float, int]] = []

    def traced_caller(messages, *, model, temperature, max_tokens, timeout):
        system = messages[0]["content"]
        user = messages[-1]["content"]
        if isinstance(user, list):
            user = "".join(p.get("text", "") for p in user if isinstance(p, dict))
        stage = "strategy" if "应诉思路" in system else ("legal_basis" if "法律规范" in system else "summarize")
        sent.append(system + "\n" + user)
        started = time.monotonic()
        result = real_caller(
            messages, model=model, temperature=temperature, max_tokens=max_tokens, timeout=timeout
        )
        timings.append((stage, time.monotonic() - started, result.total_tokens))
        flag = "OK" if result.ok else "FAIL"
        print(f"  [{flag}] {stage:<11} {timings[-1][1]:6.1f}s  tokens={result.total_tokens}")
        if not result.ok:
            print(f"         错误：{result.error[:300]}")
        return result

    print("开始三阶段调用 …")
    started_all = time.monotonic()
    result = run_pipeline(task_id, database.get_session, call_llm_fn=traced_caller)
    total_elapsed = time.monotonic() - started_all

    # 落终态（pipeline 只管报告，状态由 queue_worker 负责）
    session = database.get_session()
    task = session.get(models.Task, task_id)
    task.status = models.TASK_DONE if result.ok else models.TASK_FAILED
    task.started_at = models.utcnow()
    task.finished_at = models.utcnow()
    task.error = None if result.ok else result.error
    task.redaction_count = result.redaction_count
    task.tokens_used = result.tokens_used
    task.llm_model = model
    session.commit()

    reports = {r.stage: r.markdown for r in task.reports}
    attachments = [(a.filename, a.extract_status, a.extract_error) for a in task.attachments]
    redactions = [(r.kind, r.placeholder) for r in task.redactions]
    session.close()

    # ------------------------------------------------------------ 断言
    print("\n" + "=" * 74)
    print(" 检查项")
    print("=" * 74)
    checks: list[tuple[str, bool, str]] = []

    body = "\n".join(sent)
    leaked = [s for s in (ID_CARD, PHONE, "9135 0211M000100Y43") if s in body]
    checks.append(
        ("请求体不含原身份证/手机号", not leaked, f"命中 {len(leaked)} 处" if leaked else "0 处泄露")
    )
    checks.append(
        ("请求体包含脱敏占位符", "[身份证#1]" in body, f"含 [身份证#1]={'[身份证#1]' in body}")
    )
    checks.append(
        ("三个阶段全部成功", result.ok and len([s for s in result.stages if s.ok]) == 3,
         f"{len([s for s in result.stages if s.ok])}/3 成功，错误={result.error or '无'}")
    )
    checks.append(
        ("三阶段报告已落库", set(reports) == set(models.STAGES), f"报告阶段={sorted(reports)}")
    )
    checks.append(
        ("占位符未被编造还原", not any(s in "\n".join(reports.values()) for s in (ID_CARD, PHONE)),
         "报告中未出现原始证件号/手机号")
    )
    legal = reports.get(models.STAGE_LEGAL_BASIS, "")
    has_article = "条" in legal or "第" in legal
    checks.append(("法规整理给出条文号", has_article, f"法规整理长度 {len(legal)} 字符"))
    checks.append(
        ("解析状态符合预期",
         [s for _, s, _ in attachments] == [models.EXTRACT_OK, models.EXTRACT_OK],
         f"附件={attachments}")
    )

    ok_count = 0
    for name, passed, detail in checks:
        ok_count += 1 if passed else 0
        print(f"  [{'PASS' if passed else 'FAIL'}] {name}：{detail}")

    print("\n" + "-" * 74)
    print(f"总耗时 {total_elapsed:.1f}s，token {result.tokens_used}")
    for stage, seconds, tokens in timings:
        print(f"  {stage:<11} {seconds:6.1f}s  {tokens} tokens")
    print(f"脱敏处数 {result.redaction_count}：{redactions}")

    print("\n" + "=" * 74)
    print(" 报告正文")
    print("=" * 74)
    for stage in models.STAGES:
        title = {
            models.STAGE_SUMMARIZE: "一、案情与文件分析",
            models.STAGE_LEGAL_BASIS: "二、法规整理",
            models.STAGE_STRATEGY: "三、应诉思路",
        }[stage]
        print(f"\n### {title}\n")
        print(reports.get(stage, "（无）")[:2500])

    print("\n" + "=" * 74)
    print(f"结果：{ok_count}/{len(checks)} 项检查通过")
    print(f"数据目录保留在：{data_dir}")
    print("=" * 74)
    database.reset_engine()
    return 0 if ok_count == len(checks) else 1


if __name__ == "__main__":
    raise SystemExit(main())
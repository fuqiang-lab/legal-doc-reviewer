"""端到端演练：一次跑完 A1–A11，全部离线（假 LLM，不消耗真实 token）。

用法：
    python scripts/e2e_demo.py

行为：
* 在临时目录里建立独立数据目录（``LDR_DATA_DIR``），不污染真实 ``data/``；
* 真实走「抽取 → 脱敏 → 入库 → 三阶段 → 导出」链路，只把 LLM 与 .doc 转换器换成假实现；
* 结尾打印 A1–A11 逐条结果，任一失败退出码为 1。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
import zipfile
from io import BytesIO
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

TMP_DATA = Path(tempfile.mkdtemp(prefix="ldr-e2e-"))
os.environ["LDR_DATA_DIR"] = str(TMP_DATA)

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except (AttributeError, ValueError):
        pass

import json  # noqa: E402

from app import auth, crypto, database, models  # noqa: E402
from app.services import queue_worker, redact as redact_mod, redact_rules  # noqa: E402
from app.services.llm_client import LLMCallResult  # noqa: E402
from app.services.pipeline import run_pipeline  # noqa: E402

ID_CARD = "110101199003078234"
PHONE = "13812345678"
RESULTS: dict[str, tuple[bool, str]] = {}


def record(key: str, ok: bool, detail: str) -> None:
    RESULTS[key] = (ok, detail)
    print(f"  [{'PASS' if ok else 'FAIL'}] {key}: {detail}")


def section(title: str) -> None:
    print("\n" + "=" * 72)
    print(title)
    print("=" * 72)


# 记录所有发给"模型"的请求体，供 A3 检查
SENT: list[str] = []
STAGE_OF: list[str] = []


def fake_llm(messages, *, model, temperature, max_tokens, timeout):
    system = messages[0]["content"]
    user = messages[-1]["content"]
    if isinstance(user, list):
        user = "".join(p.get("text", "") for p in user if isinstance(p, dict))
    SENT.append(system + "\n" + user)
    if "应诉思路" in system:
        stage = "strategy"
    elif "法律规范" in system:
        stage = "legal_basis"
    else:
        stage = "summarize"
    STAGE_OF.append(stage)
    payload = {
        "summarize": {
            "summary": "原告主张被告拖欠货款，被告抗辩已部分履行。",
            "disputes": ["货款是否已付清"],
            "timeline": [{"date": "2023-03-01", "event": "签订买卖合同"}],
            "key_facts": ["合同约定 30 日内付清"],
            "parties": [{"name": "ZS", "role": "原告"}, {"name": "LS", "role": "被告"}],
            "amounts": ["120000 元"],
            "missing_info": [],
        },
        "legal_basis": {
            "laws": [
                {
                    "law_name": "《中华人民共和国民法典》",
                    "article": "第五百七十七条",
                    "content": "违约方应承担继续履行、赔偿损失等违约责任。",
                    "relevance": "货款给付义务",
                    "source": "2021 年 1 月 1 日施行",
                    "confidence": "confirmed",
                },
                {
                    "law_name": "（示范）某地方性规范",
                    "article": "【待核实】",
                    "content": "与付款期限有关的补充规定，未能确认条文号。",
                    "relevance": "付款期限",
                    "source": "【待核实】",
                    "confidence": "to_verify",
                },
            ],
            "verify_note": "地方规范条文号待人工核实。",
        },
        "strategy": {
            "positions": ["被告应支付剩余货款"],
            "defense_arguments": [
                {"point": "部分货款已通过转账支付", "basis": "银行流水（需补充）"}
            ],
            "evidence_directions": [{"item": "银行流水", "purpose": "证明已付款金额"}],
            "risks": [{"risk": "证据不足", "level": "中", "mitigation": "尽快调取流水"}],
            "next_steps": ["收齐证据后评估和解"],
        },
    }[stage]
    content = json.dumps(payload, ensure_ascii=False)
    return LLMCallResult(
        ok=True,
        content=content,
        raw=content,
        prompt_tokens=800,
        completion_tokens=400,
        model=model,
    )


def build_sample_files(base: Path) -> dict[str, Path]:
    import docx
    import pymupdf
    from PIL import Image

    base.mkdir(parents=True, exist_ok=True)
    files: dict[str, Path] = {}

    d = docx.Document()
    d.add_paragraph("民事起诉状")
    d.add_paragraph(f"原告：张三，身份证号 {ID_CARD}，联系电话 {PHONE}。")
    d.add_paragraph("诉讼请求：判令被告李四支付货款 12 万元。")
    table = d.add_table(rows=2, cols=2)
    table.cell(0, 0).text = "标的额"
    table.cell(0, 1).text = "120000 元"
    table.cell(1, 0).text = "案由"
    table.cell(1, 1).text = "买卖合同纠纷"
    files["起诉状.docx"] = base / "起诉状.docx"
    d.save(str(files["起诉状.docx"]))

    pdf = pymupdf.open()
    page = pdf.new_page()
    page.insert_text((72, 90), "Judgment: defendant shall pay.", fontsize=12)
    files["判决书.pdf"] = base / "判决书.pdf"
    pdf.save(str(files["判决书.pdf"]))
    pdf.close()

    files["证据照片.png"] = base / "证据照片.png"
    Image.new("RGB", (120, 90), "white").save(str(files["证据照片.png"]))

    files["旧文书.doc"] = base / "旧文书.doc"
    files["旧文书.doc"].write_bytes(b"\xd0\xcf\x11\xe0 legacy doc placeholder")
    return files


def main() -> int:  # noqa: PLR0915
    print(f"临时数据目录：{TMP_DATA}")

    # ---------------------------------------------------------------- A1
    section("A1 环境自检")
    from app.main_probe import find_soffice, probe_dependencies

    deps = probe_dependencies()
    missing = [d["module"] for d in deps if not d["ok"]]
    soffice = find_soffice()
    version = database.init_db()
    ok_a1 = not missing and sys.version_info >= (3, 11)
    record(
        "A1",
        ok_a1,
        f"Python {sys.version.split()[0]}，依赖 {len(deps) - len(missing)}/{len(deps)} 可用，"
        f"schema v{version}，LibreOffice={'有' if soffice else '无（按设计降级）'}",
    )

    # ---------------------------------------------------------------- 准备
    session = database.get_session()
    from app.services.pipeline import ensure_default_prompts, get_settings_row
    from app.services.model_store import create_model

    ensure_default_prompts(session)
    cfg = get_settings_row(session)
    cfg.max_workers = 1
    session.commit()

    # 模型的接口参数已迁到 model_config（支持多模型 + 激活切换）
    # 双通道：标注为「本地运行」的模型读原文；本演示要验证"原文不进云端请求体"，
    # 所以这里显式用 **cloud**（默认值），A3(请求体) 的断言才有意义。
    if not session.query(models.ModelConfig).count():
        form = type(
            "F",
            (),
            {
                "name": "演示模型",
                "api_url": "http://fake-llm/local",
                "model": "fake-model",
                "model_type": models.MODEL_TYPE_TEXT,
                "context_window": 16000,
                "max_tokens": 2048,
                "temperature": 0.2,
                "req_timeout": 60,
                "runtime": models.MODEL_RUNTIME_CLOUD,
            },
        )()
        create_model(session, form)
    session.close()

    attach_dir = TMP_DATA / "uploads"
    files = build_sample_files(attach_dir)

    def new_task(title: str, names: list[str], stance: str = "both") -> int:
        s = database.get_session()
        task = models.Task(
            title=title, status=models.TASK_PENDING, client_ip="127.0.0.1", stance=stance
        )
        s.add(task)
        s.commit()
        for name in names:
            path = files[name]
            s.add(
                models.Attachment(
                    task_id=task.id,
                    filename=name,
                    stored_path=str(path),
                    size=path.stat().st_size,
                )
            )
        s.commit()
        tid = task.id
        s.close()
        return tid

    # ---------------------------------------------------------------- A3
    section("A3 脱敏有效性")
    rules = redact_rules.load_rules()
    sample = f"原告张三，身份证 {ID_CARD}，电话 {PHONE}，卡号 6222 0212 3456 7890。"
    red = redact_mod.redact(sample)
    leaks = [s for s in (ID_CARD, PHONE, "6222021234567890") if s in red.text]
    # 占位符型（[类型#序号]）与化名型（拼音首字母 ZS / HNGS）分开核对：
    # 两类都必须「文本里出现的」与「替换记录里的」一致，且原文绝不残留。
    redacted = {i.placeholder for i in red.items}
    bracket_in_text = set(__import__("re").findall(r"\[[^\]]+#\d+\]", red.text))
    bracket_in_records = {p for p in redacted if p.startswith("[")}
    alias_in_records = {p for p in redacted if not p.startswith("[")}
    alias_ok = all(code in red.text for code in alias_in_records)
    placeholders_ok = bracket_in_text == bracket_in_records and alias_ok
    record(
        "A3",
        not leaks and placeholders_ok and len(rules.rules) >= 8,
        f"规则 {len(rules.rules)} 条；输出：{red.text[:80]}…；泄露 {len(leaks)} 处；"
        f"占位符与记录一致={bracket_in_text == bracket_in_records}；"
        f"化名({','.join(sorted(alias_in_records)) or '无'}) 已在文本中={alias_ok}",
    )

    # ---------------------------------------------------------------- A4 + A9
    section("A4 上传与解析 / A9 .doc 路径")
    tid = new_task("演示案件（多格式）", ["起诉状.docx", "判决书.pdf", "证据照片.png", "旧文书.doc"])
    result = run_pipeline(
        tid,
        database.get_session,
        call_llm_fn=fake_llm,
        soffice_path="" if not soffice else None,
    )
    s = database.get_session()
    task = s.get(models.Task, tid)
    statuses = {a.filename: a.extract_status for a in task.attachments}
    errors = {a.filename: a.extract_error for a in task.attachments}
    s.close()

    # 状态流转由 QueueWorker 负责；这里直接驱动 pipeline，需要自己落终态
    s = database.get_session()
    task = s.get(models.Task, tid)
    task.status = models.TASK_DONE if result.ok else models.TASK_FAILED
    task.started_at = task.started_at or models.utcnow()
    task.finished_at = models.utcnow()
    task.error = None if result.ok else result.error
    task.redaction_count = result.redaction_count
    task.tokens_used = result.tokens_used
    task.llm_model = "fake-model"
    s.commit()
    final_status = task.status
    s.close()

    record(
        "A4",
        result.ok
        and statuses.get("起诉状.docx") == models.EXTRACT_OK
        and statuses.get("判决书.pdf") == models.EXTRACT_OK
        and statuses.get("证据照片.png") == models.EXTRACT_SKIPPED,
        f"任务状态={final_status}；附件状态={statuses}",
    )

    # 立场：默认任务按「双方立场分别分析」，三个阶段的提示词都必须带上立场说明
    stance_blocks = [
        ("代表甲方" in x and "代表乙方" not in x)
        or ("代表乙方" in x and "代表甲方" not in x)
        or ("双方立场分别分析" in x)
        for x in SENT
    ]
    record(
        "A11",
        bool(stance_blocks) and all(stance_blocks),
        f"{len(SENT)} 个请求体都带立场说明={'是' if all(stance_blocks) else '否'}；"
        f"任务立场={models.STANCE_LABELS.get('both')}",
    )

    if soffice:
        record("A9", statuses.get("旧文书.doc") == models.EXTRACT_OK, "本机已装 LibreOffice，.doc 解析成功")
    else:
        doc_err = errors.get("旧文书.doc") or ""
        record(
            "A9",
            statuses.get("旧文书.doc") == models.EXTRACT_FAILED
            and "LibreOffice" in doc_err
            and final_status == models.TASK_DONE,
            f".doc 状态={statuses.get('旧文书.doc')}，任务仍为 {final_status}，提示：{doc_err[:50]}…",
        )

    # ---------------------------------------------------------------- A6
    section("A6 结果页数据")
    s = database.get_session()
    task = s.get(models.Task, tid)
    stages = [r.stage for r in task.reports]
    legal_md = next((r.markdown for r in task.reports if r.stage == models.STAGE_LEGAL_BASIS), "")
    s.close()
    record(
        "A6",
        stages == list(models.STAGES) and "待核实" in legal_md,
        f"三阶段报告={stages}；法规整理含「待核实」标注={'待核实' in legal_md}",
    )

    # ---------------------------------------------------------------- A3 请求体
    body = "\n".join(SENT)
    # 人名与公司名也必须挡在请求体之外（「张三」出现在样本起诉状里）
    leaked = [x for x in (ID_CARD, PHONE, "张三") if x in body]
    record(
        "A3(请求体)",
        not leaked and "[身份证#1]" in body and "ZS" in body,
        f"发送给模型的 {len(SENT)} 个请求体中敏感串/原文人名命中 {len(leaked)} 个；"
        f"含占位符={'[身份证#1]' in body}；含人名化名 ZS={'ZS' in body}",
    )

    # ---------------------------------------------------------------- A5
    section("A5 并发可控（假 LLM，sleep 1s）")

    def build_concurrency_probe(max_workers: int, task_ids: list[int]) -> tuple[bool, str]:
        spans: dict[int, tuple[float, float]] = {}

        def slow_llm(messages, *, model, temperature, max_tokens, timeout):
            time.sleep(1.0)
            return fake_llm(
                messages,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
                timeout=timeout,
            )

        def run_fn(task_id, session_factory):
            started = time.monotonic()
            res = run_pipeline(task_id, session_factory, call_llm_fn=slow_llm)
            spans[task_id] = (started, time.monotonic())
            return queue_worker.TaskRunOutcome(ok=res.ok, error=res.error)

        worker = queue_worker.QueueWorker(max_workers=max_workers, run_fn=run_fn)
        worker.start()
        try:
            for t in task_ids:
                worker.enqueue(t)
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                if len(spans) >= len(task_ids):
                    break
                time.sleep(0.1)
        finally:
            worker.stop()

        a, b = spans[task_ids[0]], spans[task_ids[1]]
        overlap = a[0] < b[1] and b[0] < a[1]
        return overlap, (
            f"max_workers={max_workers} 任务{task_ids} 区间 "
            f"[{a[0]:.2f},{a[1]:.2f}] / [{b[0]:.2f},{b[1]:.2f}] 重叠={overlap}"
        )

    t_ser1, t_ser2 = new_task("串行1", ["起诉状.docx"]), new_task("串行2", ["起诉状.docx"])
    overlap1, detail1 = build_concurrency_probe(1, [t_ser1, t_ser2])
    print("   " + detail1)

    t_par1, t_par2 = new_task("并发1", ["起诉状.docx"]), new_task("并发2", ["起诉状.docx"])
    overlap2, detail2 = build_concurrency_probe(2, [t_par1, t_par2])
    print("   " + detail2)

    record(
        "A5",
        (not overlap1) and overlap2,
        f"max_workers=1 不重叠={not overlap1}；max_workers=2 重叠={overlap2}",
    )

    # ---------------------------------------------------------------- A7
    section("A7 后台可配提示词")
    marker = "E2E关键字-QWERTY2024"
    s = database.get_session()
    tpl = s.query(models.PromptTemplate).filter_by(key="summarize").one()
    original_prompt = tpl.content
    tpl.content = tpl.content + f"\n\n请在摘要结尾注明：{marker}\n"
    s.commit()
    s.close()

    SENT.clear()
    tid_cfg = new_task("配置生效验证", ["起诉状.docx"])
    run_pipeline(tid_cfg, database.get_session, call_llm_fn=fake_llm, soffice_path="")
    prompt_has_marker = any(marker in x for x in SENT)
    record("A7", prompt_has_marker, f"新任务请求体包含修改后的关键字={prompt_has_marker}")

    s = database.get_session()
    tpl = s.query(models.PromptTemplate).filter_by(key="summarize").one()
    tpl.content = original_prompt
    s.commit()
    s.close()

    # ---------------------------------------------------------------- A8
    section("A8 导出 ZIP")

    # A10：附件脱敏副本（供云端 Agent 使用）
    from app.routes.export import build_masked_zip
    from app.services import deidentify

    s = database.get_session()
    atts = s.query(models.Attachment).filter_by(task_id=tid).all()
    copy_info = {a.filename: (a.masked_path, a.masked_error) for a in atts}
    s.close()

    docx_path = copy_info.get("起诉状.docx", (None, None))[0]
    masked_text_ok = False
    if docx_path and Path(docx_path).exists():
        import docx as _docx

        body = "\n".join(p.text for p in _docx.Document(docx_path).paragraphs)
        masked_text_ok = ID_CARD not in body and PHONE not in body and "张三" not in body
    masked_zip, missing = build_masked_zip(tid)
    zip_has_masked = bool(masked_zip) and b"masked/" in masked_zip
    # 同一压缩包里必须带三步分析结果（.docx）：下载一次即得结论 + 可外发材料
    zip_has_report = False
    if masked_zip:
        with zipfile.ZipFile(BytesIO(masked_zip)) as _zf:
            zip_has_report = any(n.endswith("_分析报告.docx") for n in _zf.namelist())
    record(
        "A10",
        bool(docx_path) and masked_text_ok and zip_has_masked and zip_has_report,
        f"脱敏副本={Path(docx_path).name if docx_path else '无'}，"
        f"副本内无原文={masked_text_ok}，脱敏 ZIP 可打包={zip_has_masked}，"
        f"同包含分析报告 .docx={zip_has_report}，未生成副本 {len(missing)} 个",
    )

    from app.routes.export import build_task_zip

    zip_bytes = build_task_zip(None)
    with zipfile.ZipFile(BytesIO(zip_bytes)) as zf:
        names = zf.namelist()
        broken = zf.testzip()
        manifest = json.loads(zf.read("tasks.json").decode("utf-8"))
        has_reports = any(n.startswith("reports/") and n.endswith(".md") for n in names)
        has_attachments = any(n.startswith("attachments/") for n in names)
        # 一键包必须同时有：分析报告 docx、原件、脱敏副本、说明文件
        has_docx = any(n.startswith("reports/") and n.endswith("_分析报告.docx") for n in names)
        has_masked = any(n.startswith("masked/") for n in names)
        has_notice = "导出说明.txt" in names
    record(
        "A8",
        "tasks.json" in names
        and has_reports
        and has_attachments
        and has_docx
        and has_masked
        and has_notice
        and broken is None,
        f"ZIP {len(zip_bytes)} 字节，{manifest['task_count']} 个任务，报告={has_reports}，"
        f"附件原件={has_attachments}，报告docx={has_docx}，脱敏副本={has_masked}，"
        f"说明={has_notice}，完整性校验={'通过' if broken is None else '损坏'}",
    )

    # ---------------------------------------------------------------- A2
    section("A2 单测全绿")
    import subprocess

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "tests", "-q"],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
    )
    tail = [ln for ln in (proc.stdout or "").splitlines() if ln.strip()][-1:]
    record("A2", proc.returncode == 0, f"pytest 退出码 {proc.returncode}，{tail[0] if tail else ''}")

    # ---------------------------------------------------------------- 汇总
    section("汇总")
    order = ["A1", "A2", "A3", "A3(请求体)", "A4", "A5", "A6", "A7", "A8", "A9", "A10", "A11"]
    passed = 0
    for key in order:
        if key not in RESULTS:
            continue
        ok, _detail = RESULTS[key]
        passed += 1 if ok else 0
        print(f"  {key:<10} {'PASS' if ok else 'FAIL'}")
    print(f"\n通过 {passed}/{len([k for k in order if k in RESULTS])}")

    database.reset_engine()
    shutil.rmtree(TMP_DATA, ignore_errors=True)
    all_ok = all(ok for ok, _ in RESULTS.values())
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
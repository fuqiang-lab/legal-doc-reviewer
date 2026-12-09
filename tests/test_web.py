"""Web 层测试：提交 / 结果列表 / 详情（验收 A4、A6）。

用 Starlette TestClient（基于 httpx），全程离线：LLM 用假实现注入到 worker。
"""

from __future__ import annotations

import io
import json
from pathlib import Path

import pytest
from PIL import Image

from app import database, models

pytest.importorskip("httpx", reason="TestClient 需要 httpx")


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #
@pytest.fixture()
def client(monkeypatch):
    from starlette.testclient import TestClient

    from app.main import create_app
    from app.services import queue_worker

    database.reset_engine()
    database.init_db()

    # 用假 run_fn 替换真实 pipeline，避免联网
    fake_outcomes: dict[int, object] = {}

    def fake_run_fn(task_id, session_factory):
        outcome = fake_outcomes.get(task_id)
        if outcome is not None:
            return outcome
        return queue_worker.TaskRunOutcome(ok=True, note="假成功")

    original_init = queue_worker.QueueWorker.__init__

    def patched_init(self, *args, **kwargs):
        kwargs["run_fn"] = fake_run_fn
        kwargs.setdefault("max_workers", 1)
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(queue_worker.QueueWorker, "__init__", patched_init)
    monkeypatch.setattr(queue_worker, "_worker", None, raising=False)

    app = create_app()
    with TestClient(app) as c:
        c.fake_outcomes = fake_outcomes  # type: ignore[attr-defined]
        # 测试需要一个激活模型，否则 pipeline 会以"未配置模型"失败
        from conftest import seed_active_model

        session = database.get_session()
        seed_active_model(session, model="fake-model")
        session.close()
        # 限流器是模块级单例、按 IP 计数，TestClient 的 host 恒为 "testclient"；
        # 整个测试会话里所有用例共用同一桶，累计到 10 次就会误报 429。
        from app.routes import web as web_mod

        web_mod.submit_limiter.reset()
        yield c
    queue_worker.stop_worker()
    database.reset_engine()


def csrf_of(client) -> str:
    resp = client.get("/")
    return resp.cookies.get("ldr_csrf", "")


def make_docx_bytes(text: str = "民事起诉状\n原告：张三\n请求判令被告支付货款 12 万元。") -> bytes:
    import docx

    document = docx.Document()
    for line in text.splitlines():
        document.add_paragraph(line)
    buf = io.BytesIO()
    document.save(buf)
    return buf.getvalue()


def make_pdf_bytes(text: str = "Civil judgment: defendant shall pay.") -> bytes:
    import pymupdf

    doc = pymupdf.open()
    page = doc.new_page()
    page.insert_text((72, 100), text, fontsize=12)
    data = doc.tobytes()
    doc.close()
    return data


def make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (40, 30), "white").save(buf, format="PNG")
    return buf.getvalue()


# --------------------------------------------------------------------------- #
# 基础页面
# --------------------------------------------------------------------------- #
def test_health_endpoint(client):
    resp = client.get("/health")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert all(d["ok"] for d in data["dependencies"])


def test_submit_page_renders_with_redaction_warning(client):
    resp = client.get("/")
    assert resp.status_code == 200
    text = resp.text
    assert "提交法律文件" in text
    assert "人名" in text and "公司名" in text, "页面必须说明人名/公司名的脱敏方式"
    assert "拼音首字母" in text, "页面必须说明按拼音首字母脱敏"
    assert "身份证#1" in text or "身份证" in text
    assert 'type="file"' in text
    assert "multiple" in text, "需要支持多文件上传"


def test_results_page_empty_state(client):
    resp = client.get("/results")
    assert resp.status_code == 200
    assert "还没有分析记录" in resp.text


def test_unknown_task_redirects(client):
    resp = client.get("/results/99999", follow_redirects=False)
    assert resp.status_code == 303
    assert resp.headers["location"] == "/results"


# --------------------------------------------------------------------------- #
# A4：上传 docx + pdf + png → 任务完成，附件状态符合预期
# --------------------------------------------------------------------------- #
def test_a4_upload_docx_pdf_png_creates_task_with_all_attachments(client):
    from app.services.pipeline import run_pipeline

    token = csrf_of(client)
    files = [
        ("files", ("起诉状.docx", make_docx_bytes(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document")),
        ("files", ("判决书.pdf", make_pdf_bytes(), "application/pdf")),
        ("files", ("证据照片.png", make_png_bytes(), "image/png")),
    ]
    resp = client.post(
        "/submit",
        data={"title": "买卖合同纠纷", "csrf_token": token},
        files=files,
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    location = resp.headers["location"]
    task_id = int(location.rsplit("/", 1)[-1])

    # 附件应已落库并保存到磁盘
    session = database.get_session()
    task = session.get(models.Task, task_id)
    assert task is not None
    assert task.title == "买卖合同纠纷"
    attachments = list(task.attachments)
    assert len(attachments) == 3
    names = {a.filename for a in attachments}
    assert names == {"起诉状.docx", "判决书.pdf", "证据照片.png"}
    for att in attachments:
        assert att.stored_path and Path(att.stored_path).exists(), "原件应已落盘"
        assert att.size > 0
    session.close()

    # 用真实 pipeline + 假 LLM 跑一遍，验证三附件状态符合预期
    from app.services.llm_client import LLMCallResult

    def fake_llm(messages, *, model, temperature, max_tokens, timeout):
        return LLMCallResult(
            ok=True,
            content=json.dumps({"summary": "假摘要", "laws": [], "positions": []}, ensure_ascii=False),
            raw="{}",
            prompt_tokens=10,
            completion_tokens=5,
            model=model,
        )

    result = run_pipeline(task_id, database.get_session, call_llm_fn=fake_llm)
    assert result.ok, result.error

    session = database.get_session()
    statuses = {a.filename: a.extract_status for a in session.get(models.Task, task_id).attachments}
    session.close()
    assert statuses["起诉状.docx"] == models.EXTRACT_OK
    assert statuses["判决书.pdf"] == models.EXTRACT_OK
    assert statuses["证据照片.png"] == models.EXTRACT_SKIPPED, "纯文本模型下图片应 skipped"


def test_submit_rejects_unsupported_type(client):
    token = csrf_of(client)
    resp = client.post(
        "/submit",
        data={"title": "x", "csrf_token": token},
        files=[("files", ("表格.xlsx", b"fake", "application/vnd.ms-excel"))],
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/"


def test_submit_rejects_bad_csrf(client):
    client.get("/")
    resp = client.post(
        "/submit",
        data={"title": "x", "csrf_token": "wrong"},
        files=[("files", ("a.docx", make_docx_bytes(), "application/octet-stream"))],
    )
    assert resp.status_code == 400


def test_submit_without_files_redirects(client):
    token = csrf_of(client)
    resp = client.post("/submit", data={"title": "x", "csrf_token": token}, follow_redirects=False)
    assert resp.status_code == 303


def test_rate_limit_blocks_burst(client):
    from app.routes import web

    web.submit_limiter.reset()
    token = csrf_of(client)
    codes = []
    for _ in range(web.submit_limiter.limit + 3):
        r = client.post(
            "/submit",
            data={"title": "flood", "csrf_token": token},
            files=[("files", ("a.docx", make_docx_bytes(), "application/octet-stream"))],
            follow_redirects=False,
        )
        codes.append(r.status_code)
    assert 429 in codes, f"应触发限流：{codes}"
    web.submit_limiter.reset()


# --------------------------------------------------------------------------- #
# A6：列表每任务一行；详情见三阶段报告与附件
# --------------------------------------------------------------------------- #
def test_a6_results_list_one_row_per_task(client):
    session = database.get_session()
    for i in range(3):
        session.add(
            models.Task(
                title=f"案件{i}",
                status=models.TASK_DONE if i < 2 else models.TASK_PENDING,
                redaction_count=i,
            )
        )
    session.commit()
    session.close()

    resp = client.get("/results")
    assert resp.status_code == 200
    # 标题会在正文与 title 属性（超长截断后悬停看全文）里各出现一次，按行统计
    assert resp.text.count('data-task-id="') == 3, "每个任务一行"
    for i in range(3):
        assert f"案件{i}</a>" in resp.text, f"案件{i} 必须出现在名称列"
    assert "已完成" in resp.text
    assert "排队中" in resp.text
    assert resp.text.count("<tr") >= 3, "每个任务一行"


def test_a6_detail_shows_three_stage_reports_and_attachments(client):
    session = database.get_session()
    task = models.Task(title="详情测试", status=models.TASK_DONE, redaction_count=2)
    session.add(task)
    session.commit()
    session.add(
        models.Attachment(
            task_id=task.id,
            filename="起诉状.docx",
            stored_path="/tmp/x.docx",
            size=1024,
            extract_status=models.EXTRACT_OK,
            char_count=100,
        )
    )
    session.add(
        models.Attachment(
            task_id=task.id,
            filename="旧文书.doc",
            stored_path="/tmp/y.doc",
            size=2048,
            extract_status=models.EXTRACT_FAILED,
            extract_error="缺少 LibreOffice，无法解析 .doc",
        )
    )
    for stage, md in (
        (models.STAGE_SUMMARIZE, "**摘要**\n\n- 争议焦点：货款"),
        (models.STAGE_LEGAL_BASIS, "| 法律 | 条文 |\n|---|---|\n| 《民法典》 | 第五百七十七条 |"),
        (models.STAGE_STRATEGY, "- 抗辩要点：已履行"),
    ):
        session.add(models.Report(task_id=task.id, stage=stage, markdown=md, raw_json="{}"))
    session.add(
        models.RedactionRecord(
            task_id=task.id, kind="身份证", placeholder="[身份证#1]", origin_snippet="110101199003078234"
        )
    )
    session.commit()
    task_id = task.id
    session.close()

    resp = client.get(f"/results/{task_id}")
    assert resp.status_code == 200
    html = resp.text
    assert "案情与文件分析" in html
    assert "法规整理" in html
    assert "应诉思路" in html
    assert "《民法典》" in html
    assert "起诉状.docx" in html and "旧文书.doc" in html
    assert "解析失败" in html
    assert "缺少 LibreOffice" in html, "解析失败原因必须显示"
    assert "未参与分析" in html, "告警区必须显式列出未参与附件"
    assert "身份证#1" in html
    assert "按拼音首字母" in html and "XXX" in html, "结果页必须说明地名/当事人替换为 XXX"


def test_detail_escapes_html_from_model_output(client):
    """模型输出必须被转义，不能注入脚本。"""
    session = database.get_session()
    task = models.Task(title="<script>alert(1)</script>", status=models.TASK_DONE)
    session.add(task)
    session.commit()
    session.add(
        models.Report(
            task_id=task.id,
            stage=models.STAGE_SUMMARIZE,
            markdown="<img src=x onerror=alert(2)>",
            raw_json=None,
        )
    )
    session.commit()
    task_id = task.id
    session.close()

    resp = client.get(f"/results/{task_id}")
    assert "<script>alert(1)</script>" not in resp.text
    assert "&lt;script&gt;" in resp.text
    assert "<img src=x" not in resp.text


def test_status_filter_works(client):
    session = database.get_session()
    session.add(models.Task(title="已完成任务", status=models.TASK_DONE))
    session.add(models.Task(title="失败任务", status=models.TASK_FAILED))
    session.commit()
    session.close()

    resp = client.get("/results?status=done")
    assert "已完成任务" in resp.text
    assert "失败任务" not in resp.text


def test_static_css_served(client):
    resp = client.get("/static/css/style.css")
    assert resp.status_code == 200
    assert "--brand" in resp.text
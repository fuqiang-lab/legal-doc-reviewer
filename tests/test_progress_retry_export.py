"""需求 2/3/4 的测试：处理进度轮询、失败重试、分阶段导出。

全部离线：LLM 用假实现，队列 worker 被换成可控的假实现。
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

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

    # 用假 run_fn：不联网，且可控"成功/失败"
    outcomes: dict[int, queue_worker.TaskRunOutcome] = {}
    handled: list[int] = []

    def fake_run_fn(task_id, session_factory):
        handled.append(task_id)
        return outcomes.get(task_id, queue_worker.TaskRunOutcome(ok=True, note="假成功"))

    original_init = queue_worker.QueueWorker.__init__

    def patched_init(self, *args, **kwargs):
        kwargs["run_fn"] = fake_run_fn
        kwargs.setdefault("max_workers", 1)
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(queue_worker.QueueWorker, "__init__", patched_init)
    monkeypatch.setattr(queue_worker, "_worker", None, raising=False)

    app = create_app()
    with TestClient(app) as c:
        c.outcomes = outcomes  # type: ignore[attr-defined]
        c.handled = handled  # type: ignore[attr-defined]

        from conftest import seed_active_model

        session = database.get_session()
        seed_active_model(session, model="fake-model")
        session.close()
        yield c
    queue_worker.stop_worker()
    database.reset_engine()


def csrf(client) -> str:
    client.get("/")
    return client.cookies.get("ldr_csrf", "")


def make_task(status: str = models.TASK_PENDING, title: str = "进度测试") -> int:
    session = database.get_session()
    task = models.Task(title=title, status=status)
    session.add(task)
    session.commit()
    tid = task.id
    session.close()
    return tid


def wait_done(tid: int, timeout: float = 10.0) -> None:
    """等后台线程把任务跑到终态。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        session = database.get_session()
        try:
            task = session.get(models.Task, tid)
            status = task.status if task else None
        finally:
            session.close()
        if status in (models.TASK_DONE, models.TASK_FAILED):
            return
        time.sleep(0.05)
    raise AssertionError(f"任务 {tid} 在 {timeout}s 内未结束")


# --------------------------------------------------------------------------- #
# 需求 2：处理进度
# --------------------------------------------------------------------------- #
def test_progress_api_shape(client):
    tid = make_task(models.TASK_RUNNING)
    resp = client.get(f"/api/tasks/{tid}/progress")
    assert resp.status_code == 200
    data = resp.json()
    assert data["id"] == tid
    assert data["status"] == models.TASK_RUNNING
    assert data["running"] is True
    assert 0 <= data["percent"] <= 100
    assert data["stage_count"] == 3
    assert isinstance(data["finished_stages"], list)


def test_progress_api_404_for_unknown_task(client):
    resp = client.get("/api/tasks/999999/progress")
    assert resp.status_code == 404
    assert resp.json()["error"] == "任务不存在"


def test_progress_api_reports_finished_stages(client):
    tid = make_task(models.TASK_RUNNING)
    session = database.get_session()
    session.add(models.Report(task_id=tid, stage=models.STAGE_SUMMARIZE, markdown="x"))
    session.commit()
    session.close()

    data = client.get(f"/api/tasks/{tid}/progress").json()
    assert data["finished_stages"] == [models.STAGE_SUMMARIZE]


def test_finished_task_is_not_running(client):
    tid = make_task(models.TASK_DONE)
    data = client.get(f"/api/tasks/{tid}/progress").json()
    assert data["running"] is False
    assert data["status"] == models.TASK_DONE


def test_detail_page_shows_progress_block_while_running(client):
    tid = make_task(models.TASK_RUNNING)
    html = client.get(f"/results/{tid}").text
    assert 'id="progress-card"' in html
    assert 'data-running="1"' in html
    assert "处理进度" in html
    assert "/api/tasks/" in html, "页面必须包含轮询接口地址（由脚本拼接）"


def test_detail_page_hides_progress_block_when_done(client):
    tid = make_task(models.TASK_DONE)
    html = client.get(f"/results/{tid}").text
    assert 'data-running="0"' in html, "已完成的任务不应继续轮询"


def test_progress_written_by_worker(client):
    """worker 跑完后进度必须收敛到 100 且标记 finished。"""
    from app.services.queue_worker import get_worker

    tid = make_task(models.TASK_PENDING)
    get_worker().enqueue(tid)
    wait_done(tid)

    session = database.get_session()
    task = session.get(models.Task, tid)
    assert task.progress_percent == 100
    assert task.progress_mode == models.PROGRESS_FINISHED
    assert task.progress_text
    session.close()


def test_progress_advances_through_stages(client):
    """pipeline 逐阶段写进度：用真实 pipeline + 假 LLM，检查中间百分比出现过。"""
    from app.services import pipeline as pipeline_mod
    from app.services.llm_client import LLMCallResult

    import docx

    tmp = Path(__import__("tempfile").mkdtemp())
    path = tmp / "材料.docx"
    doc = docx.Document()
    doc.add_paragraph("案件材料正文。")
    doc.save(str(path))

    tid = make_task(models.TASK_PENDING)
    session = database.get_session()
    session.add(models.Attachment(task_id=tid, filename="材料.docx", stored_path=str(path), size=1))
    session.commit()
    session.close()

    seen_percents: list[int] = []

    def fake_llm(messages, *, model, temperature, max_tokens, timeout):
        # 每次调用前记录一次当前进度
        s = database.get_session()
        try:
            t = s.get(models.Task, tid)
            seen_percents.append(t.progress_percent)
        finally:
            s.close()
        return LLMCallResult(ok=True, content='{"summary":"ok"}', raw="{}", model=model)

    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake_llm)
    assert result.ok, result.error
    assert len(seen_percents) == 3, "三个阶段各调用一次"
    assert seen_percents == sorted(seen_percents), f"进度必须单调递增，实际 {seen_percents}"
    assert seen_percents[0] < 100

    session = database.get_session()
    assert session.get(models.Task, tid).progress_percent == 100
    session.close()


# --------------------------------------------------------------------------- #
# 需求 3：失败重试
# --------------------------------------------------------------------------- #
def test_retry_failed_task(client):
    tid = make_task(models.TASK_FAILED, title="会失败的")
    session = database.get_session()
    task = session.get(models.Task, tid)
    task.error = "上次失败了"
    task.progress_mode = models.PROGRESS_FINISHED
    task.progress_percent = 100
    session.commit()
    session.close()

    resp = client.post(
        f"/tasks/{tid}/retry",
        data={"csrf_token": csrf(client), "next_url": f"/results/{tid}"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == f"/results/{tid}"

    wait_done(tid)
    session = database.get_session()
    task = session.get(models.Task, tid)
    assert task.status == models.TASK_DONE
    assert task.error is None, "重试成功后旧的错误信息必须清掉"
    assert task.retry_count == 1
    session.close()


def test_retry_rejects_non_failed_task(client):
    tid = make_task(models.TASK_DONE)
    resp = client.post(
        f"/tasks/{tid}/retry",
        data={"csrf_token": csrf(client)},
        follow_redirects=True,
    )
    assert "只有失败的任务可以重试" in resp.text


def test_retry_requires_csrf(client):
    tid = make_task(models.TASK_FAILED)
    resp = client.post(
        f"/tasks/{tid}/retry",
        data={"csrf_token": "bogus"},
        follow_redirects=True,
    )
    assert "页面已过期" in resp.text

    session = database.get_session()
    assert session.get(models.Task, tid).status == models.TASK_FAILED, "CSRF 失败不得改状态"
    session.close()


def test_retry_button_visible_only_for_failed(client):
    failed = make_task(models.TASK_FAILED, title="失败任务")
    done = make_task(models.TASK_DONE, title="完成任务")

    failed_html = client.get(f"/results/{failed}").text
    done_html = client.get(f"/results/{done}").text

    assert f"/tasks/{failed}/retry" in failed_html
    assert "重新分析" in failed_html
    assert f"/tasks/{done}/retry" not in done_html


def test_retry_button_on_results_list(client):
    tid = make_task(models.TASK_FAILED, title="列表里的失败任务")
    html = client.get("/results").text
    assert f"/tasks/{tid}/retry" in html
    assert "重试" in html


def test_retry_clears_previous_reports_marker(client):
    """重试会重置时间戳与错误，便于区分新旧两次运行。"""
    tid = make_task(models.TASK_FAILED)
    from app import models as m

    session = database.get_session()
    task = session.get(m.Task, tid)
    task.started_at = m.utcnow()
    task.finished_at = m.utcnow()
    task.note = "旧备注"
    session.commit()
    session.close()

    client.post(f"/tasks/{tid}/retry", data={"csrf_token": csrf(client)}, follow_redirects=False)
    session = database.get_session()
    task = session.get(m.Task, tid)
    if task.status == models.TASK_PENDING:  # 可能已被 worker 拾取
        assert task.started_at is None
        assert task.note is None
    session.close()


# --------------------------------------------------------------------------- #
# 需求 4：分阶段单独导出
# --------------------------------------------------------------------------- #
def _task_with_reports() -> int:
    tid = make_task(models.TASK_DONE, title="导出测试")
    session = database.get_session()
    for stage, body in (
        (models.STAGE_SUMMARIZE, "**摘要**\n\n原告主张被告拖欠货款。"),
        (models.STAGE_LEGAL_BASIS, "**法规**\n\n《民法典》第五百七十七条"),
        (models.STAGE_STRATEGY, "**思路**\n\n主张已过诉讼时效"),
    ):
        session.add(models.Report(task_id=tid, stage=stage, markdown=body))
    session.commit()
    session.close()
    return tid


def test_each_stage_has_its_own_export_link(client):
    tid = _task_with_reports()
    html = client.get(f"/results/{tid}").text
    for stage in models.STAGES:
        assert f"/export/task/{tid}/{stage}.md" in html, f"{stage} 缺少单独导出按钮"
    assert html.count("导出本阶段 .md") == 3


def test_single_stage_export_returns_markdown(client):
    tid = _task_with_reports()
    resp = client.get(f"/export/task/{tid}/{models.STAGE_LEGAL_BASIS}.md")
    assert resp.status_code == 200
    assert "text/markdown" in resp.headers["content-type"]
    assert "attachment" in resp.headers["content-disposition"]
    assert f"task_{tid}_{models.STAGE_LEGAL_BASIS}.md" in resp.headers["content-disposition"]

    body = resp.text
    assert "法规整理" in body, "导出内容应带阶段标题"
    assert "民法典" in body
    assert "原告主张被告拖欠货款" not in body, "不应混入其他阶段内容"


def test_single_stage_export_404_for_missing_stage(client):
    tid = _task_with_reports()
    resp = client.get(f"/export/task/{tid}/not_a_stage.md")
    assert resp.status_code == 404


def test_single_stage_export_404_for_unknown_task(client):
    resp = client.get("/export/task/999999/summarize.md")
    assert resp.status_code == 404


def test_no_export_link_for_unfinished_stage(client):
    tid = make_task(models.TASK_DONE)
    session = database.get_session()
    session.add(models.Report(task_id=tid, stage=models.STAGE_SUMMARIZE, markdown="只有第一阶段"))
    session.commit()
    session.close()

    html = client.get(f"/results/{tid}").text
    assert f"/export/task/{tid}/{models.STAGE_SUMMARIZE}.md" in html
    assert f"/export/task/{tid}/{models.STAGE_STRATEGY}.md" not in html
    assert html.count("导出本阶段 .md") == 1


def test_task_zip_export_still_works(client):
    tid = _task_with_reports()
    resp = client.get(f"/export/task/{tid}")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"

    import io
    import zipfile

    zf = zipfile.ZipFile(io.BytesIO(resp.content))
    names = zf.namelist()
    assert "tasks.json" in names
    assert "2分析报告/任务分析报告.docx" in names
    assert not any(n.endswith(".md") for n in names), f"不应再输出 Markdown 报告：{names}"
    manifest = json.loads(zf.read("tasks.json").decode("utf-8"))
    assert manifest["task_count"] == 1


def test_task_zip_also_contains_merged_docx(client):
    """一键包里的分析报告就是那一份 Word。"""
    tid = _task_with_reports()
    resp = client.get(f"/export/task/{tid}")
    assert resp.status_code == 200

    import io
    import zipfile

    import docx

    zf = zipfile.ZipFile(io.BytesIO(resp.content))
    names = zf.namelist()
    docx_names = [n for n in names if n.endswith(".docx")]
    assert docx_names == ["2分析报告/任务分析报告.docx"], f"报告只应有这一份 docx：{names}"

    document = docx.Document(io.BytesIO(zf.read(docx_names[0])))
    text = "\n".join(p.text for p in document.paragraphs)
    for title in ("一、案情与文件分析", "二、法规整理", "三、应诉思路"):
        assert any(title in p.text for p in document.paragraphs), f"缺少标题：{title}"
    assert "民法典" in text
    assert "不构成法律意见" in text
    assert not any(n.endswith(".ERROR.txt") for n in names), "Word 渲染失败必须留痕，但这里不应失败"


def test_task_zip_skips_docx_when_no_reports(client):
    """没有报告的任务不应产出空的 Word 文件。"""
    tid = make_task(models.TASK_PENDING, title="没有报告")

    import io
    import zipfile

    resp = client.get(f"/export/task/{tid}")
    assert resp.status_code == 200
    names = zipfile.ZipFile(io.BytesIO(resp.content)).namelist()
    assert "tasks.json" in names
    assert not any(n.endswith(".docx") for n in names)
    assert not any(n.startswith("2分析报告/") for n in names), "没有报告时不该建空的报告目录"


def test_task_zip_uses_numbered_chinese_folders(client, tmp_path):
    """包内结构固定：1附件原文 / 2分析报告 / 3脱敏附件。"""
    tid, _att_id = _task_with_masked_copy(tmp_path)
    _add_three_stage_reports(tid)

    import io
    import zipfile

    resp = client.get(f"/export/task/{tid}")
    names = zipfile.ZipFile(io.BytesIO(resp.content)).namelist()

    assert "1附件原文/起诉状.docx" in names, names
    assert "2分析报告/任务分析报告.docx" in names, names
    assert "3脱敏附件/起诉状.masked.docx" in names, names
    # 旧结构（英文目录 + md 报告）不得再出现
    for legacy in ("reports/", "attachments/", "masked/"):
        assert not any(n.startswith(legacy) for n in names), f"旧目录仍在：{legacy}"


def test_task_zip_bundles_report_originals_and_masked(client, tmp_path):
    """一键下载 = 分析报告(.docx) + 原件 + 脱敏附件，且三者互不混淆。"""
    tid, _att_id = _task_with_masked_copy(tmp_path)
    _add_three_stage_reports(tid)

    import io
    import zipfile

    import docx

    resp = client.get(f"/export/task/{tid}")
    assert resp.status_code == 200
    zf = zipfile.ZipFile(io.BytesIO(resp.content))
    names = zf.namelist()

    assert "2分析报告/任务分析报告.docx" in names, names
    masked_names = [n for n in names if n.startswith("3脱敏附件/")]
    assert masked_names, "脱敏副本必须进包"
    assert "导出说明.txt" in names

    notice = zf.read("导出说明.txt").decode("utf-8")
    assert "分析报告" in notice and "原件" in notice and "3脱敏附件/" in notice

    masked_text = "\n".join(
        p.text for p in docx.Document(io.BytesIO(zf.read(masked_names[0]))).paragraphs
    )
    assert "张三" not in masked_text
    assert "13812345678" not in masked_text

    original = [n for n in names if n.startswith("1附件原文/")][0]
    assert "张三" in "\n".join(
        p.text for p in docx.Document(io.BytesIO(zf.read(original))).paragraphs
    ), "1附件原文/ 下应是原件，不能拿脱敏件冒充"


# --------------------------------------------------------------------------- #
# 列表页「导出」按钮：一键导出三阶段合并文档
# --------------------------------------------------------------------------- #
def test_results_list_has_export_button_after_detail(client):
    tid = _task_with_reports()
    html = client.get("/results").text

    # 按钮必须排在「详情」之后
    detail_pos = html.index(f'href="/results/{tid}">详情')
    export_pos = html.index(f'href="/export/task/{tid}/combined.docx"')
    assert export_pos > detail_pos, "「导出」按钮应位于「详情」之后"
    assert ">导出</a>" in html


def test_results_list_export_disabled_without_report(client):
    """还没有分析结果的任务显示灰色不可点的「导出」。"""
    tid = make_task(models.TASK_PENDING, title="还在排队")
    html = client.get("/results").text
    assert f"/export/task/{tid}/combined.docx" not in html
    assert "ghost-disabled" in html
    assert "暂无可导出的内容" in html


def test_combined_markdown_contains_all_three_stages(client):
    tid = _task_with_reports()
    resp = client.get(f"/export/task/{tid}/combined.md")
    assert resp.status_code == 200
    assert "text/markdown" in resp.headers["content-type"]
    assert "attachment" in resp.headers["content-disposition"]

    body = resp.text
    for title in ("一、案情与文件分析", "二、法规整理", "三、应诉思路"):
        assert title in body, f"缺少阶段：{title}"
    assert "原告主张被告拖欠货款" in body
    assert "民法典" in body
    assert "主张已过诉讼时效" in body
    assert "不构成法律意见" in body

    # 三阶段必须按固定顺序出现
    idx = [body.index(t) for t in ("一、案情与文件分析", "二、法规整理", "三、应诉思路")]
    assert idx == sorted(idx), "阶段顺序必须是 一 → 二 → 三"


def test_combined_docx_is_valid_word_file(client):
    tid = _task_with_reports()
    resp = client.get(f"/export/task/{tid}/combined.docx")
    assert resp.status_code == 200
    assert "wordprocessingml" in resp.headers["content-type"]
    assert resp.content[:2] == b"PK", "docx 必须是 ZIP 容器"

    import io

    import docx

    document = docx.Document(io.BytesIO(resp.content))
    text = "\n".join(p.text for p in document.paragraphs)
    for title in ("一、案情与文件分析", "二、法规整理", "三、应诉思路"):
        assert any(title in p.text for p in document.paragraphs), f"缺少标题：{title}"
    assert "原告主张被告拖欠货款" in text
    assert "民法典" in text
    assert "不构成法律意见" in text


def test_combined_docx_renders_markdown_table(client):
    """法规整理阶段的 Markdown 表格必须导出成 Word 表格（回归：曾退化成竖线段落）。"""
    tid = make_task(models.TASK_DONE, title="表格导出")
    session = database.get_session()
    session.add(
        models.Report(
            task_id=tid,
            stage=models.STAGE_LEGAL_BASIS,
            markdown=(
                "| 法律 | 条文 | 要点 |\n"
                "|---|---|---|\n"
                "| 中华人民共和国民法典 | 第五百七十七条 | 违约责任 |\n"
                "| 中华人民共和国民事诉讼法 | 第三十五条 | 协议管辖 |\n"
            ),
        )
    )
    session.commit()
    session.close()

    import io

    import docx

    resp = client.get(f"/export/task/{tid}/combined.docx")
    assert resp.status_code == 200

    document = docx.Document(io.BytesIO(resp.content))
    assert len(document.tables) == 1, "Word 里应有一张真表格"
    table = document.tables[0]
    assert [c.text for c in table.rows[0].cells] == ["法律", "条文", "要点"]
    assert table.rows[1].cells[0].text == "中华人民共和国民法典"
    assert table.rows[2].cells[1].text == "第三十五条"

    # 竖线段落不能再出现（除表头外）
    leaked = [p.text for p in document.paragraphs if "|" in p.text]
    assert leaked == [], f"表格内容泄漏成段落：{leaked}"


def test_task_zip_report_docx_keeps_table(client):
    """一键包里的分析报告与列表页「导出」同源，表格也要真实还原。"""
    tid = make_task(models.TASK_DONE, title="表格进包")
    session = database.get_session()
    session.add(
        models.Report(
            task_id=tid,
            stage=models.STAGE_LEGAL_BASIS,
            markdown="| 法律 | 要点 |\n|---|---|\n| 民法典 | 违约责任 |\n",
        )
    )
    session.commit()
    session.close()

    import io
    import zipfile

    import docx

    resp = client.get(f"/export/task/{tid}")
    zf = zipfile.ZipFile(io.BytesIO(resp.content))
    document = docx.Document(io.BytesIO(zf.read("2分析报告/任务分析报告.docx")))
    assert len(document.tables) == 1
    assert document.tables[0].rows[1].cells[0].text == "民法典"


def test_combined_export_only_includes_existing_stages(client):
    tid = make_task(models.TASK_DONE, title="只有一个阶段")
    session = database.get_session()
    session.add(models.Report(task_id=tid, stage=models.STAGE_SUMMARIZE, markdown="**摘要**\n\n只有第一阶段"))
    session.commit()
    session.close()

    body = client.get(f"/export/task/{tid}/combined.md").text
    assert "一、案情与文件分析" in body
    assert "二、法规整理" not in body
    assert "三、应诉思路" not in body


def test_combined_export_404_when_no_reports(client):
    tid = make_task(models.TASK_PENDING, title="没有报告")
    for fmt in ("md", "docx"):
        resp = client.get(f"/export/task/{tid}/combined.{fmt}")
        assert resp.status_code == 404, fmt


def test_combined_export_404_for_unknown_task(client):
    for fmt in ("md", "docx"):
        resp = client.get(f"/export/task/999999/combined.{fmt}")
        assert resp.status_code == 404, fmt


def test_combined_docx_filename_is_safe(client):
    """标题里的非法字符不能破坏 Content-Disposition。"""
    tid = make_task(models.TASK_DONE, title='买卖合同/纠纷:2024*test?"')
    session = database.get_session()
    session.add(models.Report(task_id=tid, stage=models.STAGE_SUMMARIZE, markdown="内容"))
    session.commit()
    session.close()

    resp = client.get(f"/export/task/{tid}/combined.docx")
    assert resp.status_code == 200
    disposition = resp.headers["content-disposition"]
    assert "attachment" in disposition
    for ch in '\\/:*?"':
        assert ch not in disposition.split("''")[-1], f"文件名含非法字符 {ch}"


# --------------------------------------------------------------------------- #
# 脱敏附件：下载单件 / 打包 ZIP
# 注意：打包 ZIP（/export/task/{id}/masked）界面已无按钮，但按用户要求保留为接口级兜底，
# 下面的用例直接打该路由，别当成无效测试删掉。
# --------------------------------------------------------------------------- #
def _task_with_masked_copy(tmp_path: Path) -> tuple[int, int]:
    """造一个带脱敏副本的任务，返回 (task_id, attachment_id)。"""
    from app.services import deidentify

    src = tmp_path / "起诉状.docx"
    import docx

    document = docx.Document()
    document.add_paragraph("原告：张三，电话 13812345678。")
    document.save(str(src))

    out = deidentify.make_masked_copy(src, tmp_path / "masked", "起诉状.docx")
    assert out.ok, out.error

    tid = make_task(models.TASK_DONE, title="脱敏件测试")
    session = database.get_session()
    att = models.Attachment(
        task_id=tid,
        filename="起诉状.docx",
        stored_path=str(src),
        size=src.stat().st_size,
        masked_path=str(out.path),
    )
    session.add(att)
    session.commit()
    att_id = att.id
    session.close()
    return tid, att_id


def test_detail_page_offers_masked_attachment_download(client, tmp_path):
    tid, att_id = _task_with_masked_copy(tmp_path)
    html = client.get(f"/results/{tid}").text
    assert f"/export/task/{tid}/masked/{att_id}" in html
    assert "下载脱敏件" in html


def test_detail_page_has_exactly_one_export_button(client, tmp_path):
    """只保留一个按钮：一键拿到原件 + 分析报告 + 脱敏附件。"""
    tid, _att_id = _task_with_masked_copy(tmp_path)
    _add_three_stage_reports(tid)
    html = client.get(f"/results/{tid}").text

    assert "导出本任务数据（ZIP）" in html
    assert f'href="/export/task/{tid}"' in html
    # 旧的独立脱敏包入口必须消失（单件「下载脱敏件」链接保留）
    assert f'href="/export/task/{tid}/masked"' not in html, "不应再有第二个打包下载按钮"
    assert html.count(f'href="/export/task/{tid}"') == 1, "打包下载入口只应出现一次"


def test_download_single_masked_attachment(client, tmp_path):
    tid, att_id = _task_with_masked_copy(tmp_path)
    resp = client.get(f"/export/task/{tid}/masked/{att_id}")
    assert resp.status_code == 200
    assert resp.content[:2] == b"PK", "docx 是 ZIP 容器"

    import io

    import docx

    text = "\n".join(p.text for p in docx.Document(io.BytesIO(resp.content)).paragraphs)
    assert "13812345678" not in text
    assert "张三" not in text, "下载到的必须是脱敏件而非原件"


def test_masked_attachment_404_when_missing(client, tmp_path):
    tid, att_id = _task_with_masked_copy(tmp_path)
    # 客户端的“附件不存在”分支：换个不存在的 attachment id
    assert client.get(f"/export/task/{tid}/masked/999999").status_code == 404


def test_masked_zip_contains_only_masked_files(client, tmp_path):
    tid, _att_id = _task_with_masked_copy(tmp_path)
    resp = client.get(f"/export/task/{tid}/masked")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"

    import io
    import zipfile

    zf = zipfile.ZipFile(io.BytesIO(resp.content))
    names = zf.namelist()
    assert any(n.startswith("masked/") and n.endswith(".masked.docx") for n in names)
    assert "脱敏说明.txt" in names
    assert not any(n.startswith("attachments/") for n in names), "不得混入原件"
    notice = zf.read("脱敏说明.txt").decode("utf-8")
    assert "脱敏" in notice
    assert "图片无法自动脱敏" in notice


def test_masked_zip_404_when_no_masked_copy(client):
    tid = make_task(models.TASK_DONE, title="没有脱敏件")
    resp = client.get(f"/export/task/{tid}/masked")
    assert resp.status_code == 404


def test_masked_zip_404_for_unknown_task(client):
    assert client.get("/export/task/999999/masked").status_code == 404


def test_masked_zip_rejects_path_traversal_in_filename(client, tmp_path):
    """上传文件名不可信：ZIP 条目只能是平铺文件名，不能带 ../ 逃逸目录。"""
    from app.services import deidentify

    src = tmp_path / "evil.docx"
    import docx

    document = docx.Document()
    document.add_paragraph("正文")
    document.save(str(src))
    out = deidentify.make_masked_copy(src, tmp_path / "masked", "evil.docx")
    assert out.ok, out.error

    tid = make_task(models.TASK_DONE, title="路径穿越")
    session = database.get_session()
    session.add(
        models.Attachment(
            task_id=tid,
            filename="../../evil.docx",
            stored_path=str(src),
            size=src.stat().st_size,
            masked_path=str(out.path),
        )
    )
    session.commit()
    session.close()

    import io
    import zipfile

    resp = client.get(f"/export/task/{tid}/masked")
    assert resp.status_code == 200
    names = zipfile.ZipFile(io.BytesIO(resp.content)).namelist()
    for name in names:
        assert ".." not in name, f"ZIP 条目不得含 ..：{name}"
        assert not name.startswith("/"), f"ZIP 条目不得是绝对路径：{name}"
    assert any(n.startswith("masked/") for n in names)


def test_masked_zip_lists_attachments_without_copy(client, tmp_path):
    """缺脱敏件的附件要在说明文件里列出原因，不能静默省略。"""
    tid, _att_id = _task_with_masked_copy(tmp_path)
    session = database.get_session()
    session.add(
        models.Attachment(
            task_id=tid,
            filename="坏文件.docx",
            stored_path=str(tmp_path / "坏文件.docx"),
            size=1,
            masked_error="docx 打开失败",
        )
    )
    session.commit()
    session.close()

    import io
    import zipfile

    resp = client.get(f"/export/task/{tid}/masked")
    zf = zipfile.ZipFile(io.BytesIO(resp.content))
    notice = zf.read("脱敏说明.txt").decode("utf-8")
    assert "坏文件.docx" in notice
    assert "docx 打开失败" in notice


# --------------------------------------------------------------------------- #
# 附件压缩包同时给出三步分析结果（.docx）与脱敏附件
# --------------------------------------------------------------------------- #
def _add_three_stage_reports(tid: int) -> None:
    session = database.get_session()
    for stage, body in (
        (models.STAGE_SUMMARIZE, "**摘要**\n\n原告主张被告拖欠货款。"),
        (models.STAGE_LEGAL_BASIS, "**法规**\n\n《民法典》第五百七十七条"),
        (models.STAGE_STRATEGY, "**思路**\n\n主张已过诉讼时效"),
    ):
        session.add(models.Report(task_id=tid, stage=stage, markdown=body))
    session.commit()
    session.close()


def test_masked_zip_also_ships_analysis_docx(client, tmp_path):
    """下载一次压缩包 = 三步分析结果（Word）+ 全部脱敏附件。"""
    tid, _att_id = _task_with_masked_copy(tmp_path)
    _add_three_stage_reports(tid)

    import io
    import zipfile

    import docx

    resp = client.get(f"/export/task/{tid}/masked")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"

    zf = zipfile.ZipFile(io.BytesIO(resp.content))
    names = zf.namelist()

    report_names = [n for n in names if n.endswith("_分析报告.docx")]
    assert len(report_names) == 1, f"压缩包里应恰好有一份分析报告：{names}"
    report = report_names[0]
    assert "/" not in report, "分析报告应平铺在压缩包根目录"

    document = docx.Document(io.BytesIO(zf.read(report)))
    text = "\n".join(p.text for p in document.paragraphs)
    for title in ("一、案情与文件分析", "二、法规整理", "三、应诉思路"):
        assert any(title in p.text for p in document.paragraphs), f"缺少标题：{title}"
    assert "原告主张被告拖欠货款" in text
    assert "民法典" in text
    assert "不构成法律意见" in text

    assert any(n.startswith("masked/") for n in names), "脱敏附件必须同包给出"
    assert not any(n.startswith("attachments/") for n in names), "不得混入原件"

    notice = zf.read("脱敏说明.txt").decode("utf-8")
    assert "分析结果" in notice and report in notice
    assert "图片无法自动脱敏" in notice


def test_masked_zip_report_filename_has_no_illegal_chars(client, tmp_path):
    """案件标题里的非法字符不能进 ZIP 条目名。"""
    tid, _att_id = _task_with_masked_copy(tmp_path)
    session = database.get_session()
    task = session.get(models.Task, tid)
    task.title = '买卖合同/纠纷:2024*test?"'
    session.commit()
    session.close()
    _add_three_stage_reports(tid)

    import io
    import zipfile

    resp = client.get(f"/export/task/{tid}/masked")
    names = zipfile.ZipFile(io.BytesIO(resp.content)).namelist()
    report_names = [n for n in names if n.endswith("_分析报告.docx")]
    assert report_names, names
    for ch in '\\/:*?"':
        assert ch not in report_names[0], f"ZIP 条目名含非法字符 {ch}"


def test_masked_zip_notes_missing_report(client, tmp_path):
    """还没有分析结果时，说明文件要写明「未包含」，不能静默省略。"""
    tid, _att_id = _task_with_masked_copy(tmp_path)

    import io
    import zipfile

    zf = zipfile.ZipFile(io.BytesIO(client.get(f"/export/task/{tid}/masked").content))
    assert not any(n.endswith(".docx") and not n.startswith("masked/") for n in zf.namelist())
    notice = zf.read("脱敏说明.txt").decode("utf-8")
    assert "未包含" in notice
    assert "分析报告" in notice or "分析结果" in notice
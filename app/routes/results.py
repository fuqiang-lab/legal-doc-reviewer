"""结果列表与详情页。"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import select

from app import models
from app.database import get_session
from app.routes import web
from app.services import stance as stance_mod
from app.services import task_title as task_title_mod
from app.services.pipeline import build_warnings_block
from app.services.queue_worker import get_worker

router = APIRouter()

STATUS_TEXT = {
    models.TASK_PENDING: "排队中",
    models.TASK_RUNNING: "处理中",
    models.TASK_DONE: "已完成",
    models.TASK_FAILED: "失败",
}
EXTRACT_TEXT = {
    models.EXTRACT_OK: "已解析",
    models.EXTRACT_EMPTY: "无文字",
    models.EXTRACT_FAILED: "解析失败",
    models.EXTRACT_SKIPPED: "未参与",
}
STAGE_TITLES = {
    models.STAGE_SUMMARIZE: "一、案情与文件分析",
    models.STAGE_LEGAL_BASIS: "二、法规整理",
    models.STAGE_STRATEGY: "三、应诉思路",
}


def _duration(task: models.Task) -> str:
    if not task.started_at or not task.finished_at:
        return "—"
    seconds = (task.finished_at - task.started_at).total_seconds()
    if seconds < 60:
        return f"{seconds:.0f} 秒"
    return f"{seconds / 60:.1f} 分钟"


def markdown_to_html(text: str) -> str:
    """极简 Markdown 渲染（够用即可，避免引入额外依赖）。

    支持：标题、表格、列表、加粗、行内代码、引用块、段落。
    **先做 HTML 转义**再转换，避免模型输出注入脚本。
    """
    import html as html_mod
    import re

    escaped = html_mod.escape(text or "")

    def inline(s: str) -> str:
        s = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", s)
        s = re.sub(r"`([^`]+)`", r"<code>\1</code>", s)
        return s

    lines = escaped.split("\n")
    out: list[str] = []
    in_list = False
    in_table = False

    def close_list() -> None:
        nonlocal in_list
        if in_list:
            out.append("</ul>")
            in_list = False

    def close_table() -> None:
        nonlocal in_table
        if in_table:
            out.append("</tbody></table>")
            in_table = False

    for raw in lines:
        line = raw.rstrip()
        if line.startswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            if all(set(c) <= set("-: ") and c for c in cells):
                continue
            if not in_table:
                close_list()
                out.append('<table class="md-table"><tbody>')
                in_table = True
            row = "".join(f"<td>{inline(c)}</td>" for c in cells)
            out.append(f"<tr>{row}</tr>")
            continue
        close_table()

        if line.startswith(">"):
            close_list()
            out.append(f'<blockquote>{inline(line.lstrip("> ").strip())}</blockquote>')
        elif line.startswith("### "):
            close_list()
            out.append(f"<h4>{inline(line[4:])}</h4>")
        elif line.startswith("## "):
            close_list()
            out.append(f"<h3>{inline(line[3:])}</h3>")
        elif line.startswith("# "):
            close_list()
            out.append(f"<h2>{inline(line[2:])}</h2>")
        elif line.startswith(("- ", "* ")):
            if not in_list:
                out.append("<ul>")
                in_list = True
            out.append(f"<li>{inline(line[2:])}</li>")
        elif not line.strip():
            close_list()
        else:
            close_list()
            out.append(f"<p>{inline(line)}</p>")
    close_list()
    close_table()
    return "\n".join(out)


@router.get("/results", response_class=HTMLResponse)
def list_results(request: Request, status: str = "") -> HTMLResponse:
    from sqlalchemy.orm import selectinload

    session = get_session()
    try:
        query = (
            select(models.Task)
            .options(
                selectinload(models.Task.attachments),
                selectinload(models.Task.reports),
            )
            .order_by(models.Task.created_at.desc(), models.Task.id.desc())
        )
        if status in models.TASK_STATUSES:
            query = query.where(models.Task.status == status)
        tasks = session.scalars(query).all()
        # 会话关闭后懒加载不可用，这里先取出模板需要的派生数据
        rows = []
        for t in tasks:
            filenames = [a.filename for a in t.attachments]
            rows.append(
                {
                    "id": t.id,
                    "title": t.title,
                    # 多文件任务的份数徽标（单文件/手填名称时为空串）
                    "count_badge": task_title_mod.count_badge(t.title, filenames),
                    "status": t.status,
                    "note": t.note,
                    "stance": stance_mod.normalize_stance(getattr(t, "stance", None)),
                    "redaction_count": t.redaction_count,
                    "created_at": t.created_at,
                    "duration": _duration(t),
                    # 有任一阶段报告才显示可点击的「导出」按钮
                    "has_report": bool(t.reports),
                    "attachments": [
                        {
                            "filename": a.filename,
                            "extract_status": a.extract_status,
                        }
                        for a in t.attachments
                    ],
                }
            )
    finally:
        session.close()

    return web.render(
        request,
        "results.html",
        active="results",
        tasks=rows,
        status_text=STATUS_TEXT,
        extract_text=EXTRACT_TEXT,
        stance_labels=stance_mod.STANCE_LABELS,
        status_filter=status,
    )


@router.get("/results/{task_id}", response_class=HTMLResponse)
def result_detail(request: Request, task_id: int):
    session = get_session()
    try:
        task = session.get(models.Task, task_id)
        if task is None:
            response = RedirectResponse(url="/results", status_code=303)
            web.add_flash(response, f"任务 #{task_id} 不存在。", "error")
            return response

        attachments = list(task.attachments)
        reports = {r.stage: r for r in task.reports}
        redactions = list(task.redactions)

        warnings: list[str] = []
        for line in build_warnings_block(attachments):
            warnings.append(line.lstrip("> ").strip())

        # 脱敏副本是否真的可下载（会话关闭后不能再访问路径，先算好）
        attach_views = []
        for att in attachments:
            masked_available = bool(att.masked_path and Path(att.masked_path).exists())
            attach_views.append(
                {
                    "id": att.id,
                    "filename": att.filename,
                    "size": att.size,
                    "page_count": att.page_count,
                    "char_count": att.char_count,
                    "extract_status": att.extract_status,
                    "extract_error": att.extract_error,
                    "masked_available": masked_available,
                    "masked_error": att.masked_error,
                }
            )

        stage_views = []
        for stage in models.STAGES:
            report = reports.get(stage)
            stage_views.append(
                {
                    "stage": stage,
                    "title": STAGE_TITLES[stage],
                    "ok": report is not None,
                    "html": markdown_to_html(report.markdown if report else ""),
                }
            )
        if not reports and task.status in (models.TASK_PENDING, models.TASK_RUNNING):
            stage_views = []

        # 轮询用的快照：避免模板在会话关闭后访问 ORM 对象
        progress = {
            "status": task.status,
            "mode": task.progress_mode,
            "percent": task.progress_percent,
            "text": task.progress_text,
            "retry_count": task.retry_count or 0,
            "running": task.status in (models.TASK_PENDING, models.TASK_RUNNING),
        }
        finished_stages = [s for s in models.STAGES if s in reports]
    finally:
        session.close()

    return web.render(
        request,
        "result_detail.html",
        active="results",
        task=task,
        attachments=attachments,
        attach_views=attach_views,
        redactions=redactions,
        warnings=warnings,
        stage_views=stage_views,
        status_text=STATUS_TEXT,
        extract_text=EXTRACT_TEXT,
        stance=stance_mod.normalize_stance(getattr(task, "stance", None)),
        stance_labels=stance_mod.STANCE_LABELS,
        progress=progress,
        finished_stages=finished_stages,
    )


# --------------------------------------------------------------------------- #
# 进度轮询（前端每 2 秒拉一次）
# --------------------------------------------------------------------------- #
@router.get("/api/tasks/{task_id}/progress")
def task_progress(task_id: int):
    """返回任务进度的最小 JSON。已结束时 ``running=False``，前端据此停止轮询。"""
    session = get_session()
    try:
        task = session.get(models.Task, task_id)
        if task is None:
            return JSONResponse({"error": "任务不存在"}, status_code=404)
        finished_stages = list(
            session.scalars(
                select(models.Report.stage).where(models.Report.task_id == task_id)
            ).all()
        )
        return JSONResponse(
            {
                "id": task.id,
                "status": task.status,
                "status_text": STATUS_TEXT.get(task.status, task.status),
                "mode": task.progress_mode,
                "percent": task.progress_percent,
                "text": task.progress_text,
                "retry_count": task.retry_count or 0,
                "running": task.status in (models.TASK_PENDING, models.TASK_RUNNING),
                "error": task.error,
                "finished_stages": finished_stages,
                "stage_count": len(models.STAGES),
            }
        )
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# 失败重试
# --------------------------------------------------------------------------- #
@router.post("/tasks/{task_id}/retry")
def task_retry(
    request: Request,
    task_id: int,
    csrf_token: str = Form(default=""),
    next_url: str = Form(default=""),
):
    """把失败任务重新排队。只允许 failed 状态，且必须通过 CSRF 校验。"""
    if not web.check_csrf(request, csrf_token):
        response = RedirectResponse(url=next_url or f"/results/{task_id}", status_code=303)
        web.add_flash(response, "页面已过期，请刷新后重试。", "error")
        return response

    ok, message = get_worker().retry(task_id)
    response = RedirectResponse(url=next_url or f"/results/{task_id}", status_code=303)
    web.add_flash(response, message, "success" if ok else "error")
    return response
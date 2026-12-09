"""提交页与提交接口。"""

from __future__ import annotations

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, RedirectResponse

from app import models
from app.database import get_session
from app.routes import web
from app.services import redact_rules
from app.services import stance as stance_mod
from app.services import task_title as task_title_mod
from app.services.extract import is_supported
from app.services.queue_worker import get_worker

router = APIRouter()

MAX_FILES = 10
MAX_SIZE_MB = 40
MAX_SIZE = MAX_SIZE_MB * 1024 * 1024


def _page_context() -> dict:
    """提交页（含错误回显）共用的模板参数：立场下拉的选项来自同一个常量。"""
    return {
        "max_files": MAX_FILES,
        "max_size_mb": MAX_SIZE_MB,
        "stances": [(value, stance_mod.STANCE_LABELS[value]) for value in stance_mod.STANCES],
        # 页面上预选甲方；服务端兜底仍是 both（见 stance.STANCE_DEFAULT 的注释）
        "default_stance": stance_mod.STANCE_UI_DEFAULT,
    }


@router.get("/", response_class=HTMLResponse)
def index(request: Request) -> HTMLResponse:
    return web.render(request, "submit.html", active="submit", **_page_context())


@router.post("/submit")
async def submit(
    request: Request,
    files: list[UploadFile] = File(default=[]),
    title: str = Form(default=""),
    stance: str = Form(default=""),
    csrf_token: str = Form(default=""),
):
    if not web.check_csrf(request, csrf_token):
        response = web.render(
            request, "submit.html", status_code=400, active="submit", **_page_context()
        )
        web.add_flash(response, "页面已过期，请刷新后重新提交。", "error")
        return response

    ip = web.client_ip(request)
    allowed, _remaining = web.submit_limiter.allow(ip)
    if not allowed:
        response = web.render(
            request, "submit.html", status_code=429, active="submit", **_page_context()
        )
        web.add_flash(response, "提交过于频繁，请稍后再试。", "error")
        return response

    real_files = [f for f in files if f and f.filename]
    if not real_files:
        response = RedirectResponse(url="/", status_code=303)
        web.add_flash(response, "没有收到文件，请重新选择。", "error")
        return response
    if len(real_files) > MAX_FILES:
        response = RedirectResponse(url="/", status_code=303)
        web.add_flash(response, f"一次最多上传 {MAX_FILES} 个文件。", "error")
        return response

    unsupported = [f.filename for f in real_files if not is_supported(f.filename)]
    if unsupported:
        response = RedirectResponse(url="/", status_code=303)
        web.add_flash(response, "不支持的文件类型：" + "、".join(unsupported), "error")
        return response

    session = get_session()
    try:
        # 立场非法/未提交一律收敛为 both，不因拼错就 500；原值不可读时只在这里兜底。
        # 标题优先级：用户填写 → 第一个附件名（多文件）→ 分析任务 #编号。
        # 份数**不进标题字符串**，由结果列表按附件数渲染成徽标（task_title.count_badge），
        # 免得名字一长后缀就被标题列的省略号吃掉。
        # 前两条入库前就能算出来，因此只 commit 一次；只有退到编号时才需要第二次
        # commit（编号要等 id 生成），而不带编号的标题会让结果列表一排「未命名」。
        task = models.Task(
            title=task_title_mod.derive_title(title, [f.filename for f in real_files]),
            status=models.TASK_PENDING,
            client_ip=ip,
            stance=stance_mod.normalize_stance(stance),
        )
        session.add(task)
        session.commit()
        if not task.title:
            task.title = task_title_mod.truncate_title(f"分析任务 #{task.id}")
            session.commit()
        task_id = task.id

        saved: list[int] = []
        for upload in real_files:
            target = web.attachment_path(task_id, upload.filename or "未命名")
            size = 0
            try:
                with target.open("wb") as fh:
                    while True:
                        chunk = await upload.read(1024 * 1024)
                        if not chunk:
                            break
                        size += len(chunk)
                        if size > MAX_SIZE:
                            raise ValueError("文件过大")
                        fh.write(chunk)
            except Exception as exc:  # noqa: BLE001
                target.unlink(missing_ok=True)
                session.add(
                    models.Attachment(
                        task_id=task_id,
                        filename=upload.filename or "未命名",
                        stored_path=None,
                        size=0,
                        mime="",
                        extract_status=models.EXTRACT_FAILED,
                        extract_error=f"保存失败：{type(exc).__name__}: {exc}",
                    )
                )
                session.commit()
                continue

            att = models.Attachment(
                task_id=task_id,
                filename=upload.filename or "未命名",
                stored_path=str(target),
                size=size,
                mime=upload.content_type or "",
                extract_status=models.EXTRACT_OK,
            )
            session.add(att)
            session.commit()
            saved.append(att.id)
    finally:
        session.close()

    get_worker().enqueue(task_id)

    response = RedirectResponse(url=f"/results/{task_id}", status_code=303)
    web.add_flash(
        response,
        f"已提交 {len(saved)} 个文件，任务 #{task_id} 已进入队列"
        f"（立场：{stance_mod.stance_label(stance)}）。",
        "success",
    )
    return response
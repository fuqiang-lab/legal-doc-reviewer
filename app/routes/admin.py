"""后台配置：登录、LLM 设置、提示词、脱敏规则编辑。"""

from __future__ import annotations

from pathlib import Path

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app import auth, crypto, models, settings as app_settings
from app.database import get_session
from app.routes import web
from app.services import law_index, model_store, redact_rules, task_admin
from app.services import task_title as task_title_mod
from app.services.llm_client import http_call_llm
from app.services.pipeline import get_settings_row, load_prompts

router = APIRouter(prefix="/admin")

LOGIN_FAILED_TEXT = "口令不正确"

TASK_STATUS_TEXT = {
    models.TASK_PENDING: "排队中",
    models.TASK_RUNNING: "处理中",
    models.TASK_DONE: "已完成",
    models.TASK_FAILED: "失败",
}


def _guard(request: Request):
    return auth.require_admin(request)


# --------------------------------------------------------------------------- #
# 登录 / 登出
# --------------------------------------------------------------------------- #
@router.get("/login", response_class=HTMLResponse)
def login_page(request: Request) -> HTMLResponse:
    if auth.is_authenticated(request):
        return RedirectResponse(url="/admin", status_code=303)
    return web.render(request, "admin/login.html", active="admin")


@router.post("/login")
def login_submit(
    request: Request,
    password: str = Form(default=""),
    csrf_token: str = Form(default=""),
):
    if not web.check_csrf(request, csrf_token):
        response = web.render(request, "admin/login.html", status_code=400, active="admin",
                              error="页面已过期，请重试")
        return response
    if not auth.verify_password(password):
        return web.render(
            request, "admin/login.html", status_code=401, active="admin", error=LOGIN_FAILED_TEXT
        )
    response = RedirectResponse(url="/admin", status_code=303)
    auth.set_session_cookie(response, auth.make_token())
    web.add_flash(response, "已登录后台。", "success")
    return response


@router.get("/logout")
def logout(request: Request):
    response = RedirectResponse(url="/admin/login", status_code=303)
    auth.clear_session_cookie(response)
    return response


# --------------------------------------------------------------------------- #
# LLM 设置
# --------------------------------------------------------------------------- #
@router.get("", response_class=HTMLResponse)
def settings_page(request: Request):
    redirect = _guard(request)
    if redirect:
        return redirect

    session = get_session()
    try:
        cfg = get_settings_row(session)
        active = model_store.ensure_active(session)
        active_model = (
            {
                "name": active.name,
                "model": active.model,
                "api_url": active.api_url,
            }
            if active is not None
            else None
        )
        rules = redact_rules.load_rules()
        law_dir_text = (cfg.law_md_dir or "").strip()
        env_law_dir = app_settings.law_md_dir()
        # 生效目录 = 后台配置优先，环境变量只作兜底（和 pipeline 取路径的顺序保持一致）。
        # 反过来会让这个页面的选择器看起来「只读」：选了、存了，却不生效。
        effective_law_dir = (Path(law_dir_text) if law_dir_text else None) or env_law_dir
        law_info = law_index.inspect_library(effective_law_dir)
        law_dir_env_active = env_law_dir is not None and not law_dir_text
    finally:
        session.close()

    return web.render(
        request,
        "admin/settings.html",
        active="admin",
        cfg=cfg,
        active_model=active_model,
        rules_errors=list(rules.errors),
        rules_count=len(rules.rules),
        rules_path=str(redact_rules.rules_path()),
        law_dir_text=law_dir_text,
        law_info=law_info,
        law_dir_from_env=env_law_dir is not None,
        law_dir_env_active=law_dir_env_active,
        law_dir_env=str(env_law_dir) if env_law_dir is not None else "",
        law_dir_shortcuts=app_settings.law_dir_shortcuts(),
    )


@router.get("/law-dirs")
def law_dirs(request: Request, path: str = ""):
    """目录浏览：返回 ``path`` 下的一级子目录，供后台选择法规库目录。

    只列目录、不读文件内容；每个条目附带 ``is_library`` 标记（是否含
    ``_index.json``），前端据此把合法法规库标出来。

    必须登录：这个接口会暴露服务端文件系统结构。
    """
    redirect = _guard(request)
    if redirect:
        return redirect

    target = (path or "").strip()
    if not target:
        # 第一次打开：优先落在当前生效的法规库上，其次是第一个快捷入口
        env_dir = app_settings.law_md_dir()
        shortcuts = app_settings.law_dir_shortcuts()
        target = str(env_dir) if env_dir is not None else (shortcuts[0][1] if shortcuts else "/")

    listing = law_index.list_subdirs(target)
    payload = {
        "ok": listing.ok,
        "path": listing.path,
        "parent": listing.parent,
        "error": listing.error,
        "truncated": listing.truncated,
        "entries": [
            {"name": e.name, "path": e.path, "is_library": e.is_library, "label": e.label}
            for e in listing.entries
        ],
    }
    return JSONResponse(payload)


@router.post("")
def settings_save(
    request: Request,
    max_workers: int = Form(default=1),
    redact_enabled: str = Form(default=""),
    store_original: str = Form(default=""),
    law_md_dir: str = Form(default=""),
    csrf_token: str = Form(default=""),
):
    redirect = _guard(request)
    if redirect:
        return redirect
    if not web.check_csrf(request, csrf_token):
        response = RedirectResponse(url="/admin", status_code=303)
        web.add_flash(response, "页面已过期，请刷新重试。", "error")
        return response

    # 法规库路径：不合法时拒绝保存并说明原因，而不是静默存一个坏路径
    raw_law_dir = (law_md_dir or "").strip()
    law_status = None
    if raw_law_dir:
        law_status = law_index.inspect_library(Path(raw_law_dir))
        if not law_status.ok:
            response = RedirectResponse(url="/admin", status_code=303)
            web.add_flash(response, f"法规库路径未保存：{law_status.error}", "error")
            return response

    session = get_session()
    try:
        cfg = get_settings_row(session)
        cfg.max_workers = max(1, min(int(max_workers), 16))
        cfg.redact_enabled = redact_enabled == "on"
        cfg.store_original = store_original == "on"
        cfg.law_md_dir = raw_law_dir
        session.commit()
        workers = cfg.max_workers
    finally:
        session.close()

    # 并发数热更新
    from app.services import queue_worker

    queue_worker.get_worker().set_max_workers(workers)

    response = RedirectResponse(url="/admin", status_code=303)
    web.add_flash(response, _saved_flash(workers, raw_law_dir), "success")
    return response


def _saved_flash(workers: int, raw_law_dir: str) -> str:
    """拼接「配置已保存」的提示语。

    关键：**按实际生效的配置说话**，而不是只看这次提交的表单值。
    生效顺序是「后台配置 → 环境变量 LDR_LAW_MD_DIR 兜底」（见 settings.law_md_dir），
    所以表单留空、而环境变量已指定法规库时，说「未配置法规库」就是自相矛盾的
    错误提示——用户会以为法条核验没生效。
    """
    head = f"配置已保存（并发数 {workers}"
    env_dir = app_settings.law_md_dir()
    db_dir = Path(raw_law_dir) if raw_law_dir else None
    effective = db_dir or env_dir

    if effective is None:
        return head + "；未配置法规库，引用将标注待核实）。"

    info = law_index.inspect_library(effective)
    if not info.ok:
        if db_dir is not None:
            # 表单值不合法在保存前已被拒绝，走到这里说明是环境变量兜底的那个坏了
            return head + f"；但法规库不可用：{info.error}）。"
        return head + f"；但环境变量 LDR_LAW_MD_DIR 指向的法规库不可用：{info.error}）。"

    scale = f"{info.laws} 部法、{info.articles} 条条文"
    if db_dir is not None and env_dir is not None:
        note = (
            f"法规库按本页配置 {db_dir} 生效，共 {scale}；"
            f"环境变量 LDR_LAW_MD_DIR={env_dir} 只在本页留空时兜底"
        )
    elif db_dir is not None:
        note = f"法规库按本页配置 {db_dir} 生效，共 {scale}"
    else:
        note = f"法规库由环境变量 LDR_LAW_MD_DIR={env_dir} 兜底指定，共 {scale}；填上本页配置即以此为准"
    return head + f"；{note}）。"


@router.post("/test-connection")
def test_connection(request: Request, csrf_token: str = Form(default="")):
    redirect = _guard(request)
    if redirect:
        return redirect
    if not web.check_csrf(request, csrf_token):
        response = RedirectResponse(url="/admin", status_code=303)
        web.add_flash(response, "页面已过期，请刷新重试。", "error")
        return response

    session = get_session()
    try:
        cfg = model_store.ensure_active(session)
        if cfg is None:
            response = RedirectResponse(url="/admin", status_code=303)
            web.add_flash(response, "还没有激活的模型，请先到「模型配置」新增并激活。", "error")
            return response
        api_url, model, name = cfg.api_url, cfg.model, cfg.name
        timeout = cfg.req_timeout
        try:
            key = crypto.decrypt(cfg.api_key_encrypted)
        except crypto.CryptoError as exc:
            response = RedirectResponse(url="/admin", status_code=303)
            web.add_flash(response, f"测试失败：{exc}", "error")
            return response
    finally:
        session.close()

    response = RedirectResponse(url="/admin", status_code=303)
    if not api_url or not model:
        web.add_flash(response, f"模型「{name}」的 API 地址或模型名为空，请先在「模型配置」填写。", "error")
        return response

    result = http_call_llm(
        api_url,
        key,
        [{"role": "user", "content": "你好，请只回复：OK"}],
        model=model,
        temperature=0.0,
        max_tokens=16,
        timeout=min(timeout, 60),
    )
    if result.ok:
        web.add_flash(
            response,
            f"「{name}」连接成功（{result.elapsed_ms} ms，返回：{result.content.strip()[:60]}）",
            "success",
        )
    else:
        web.add_flash(response, f"「{name}」连接失败：{result.error}", "error")
    return response


# --------------------------------------------------------------------------- #
# 多模型配置
# --------------------------------------------------------------------------- #
@router.get("/models", response_class=HTMLResponse)
def models_page(request: Request, edit: int = 0):
    redirect = _guard(request)
    if redirect:
        return redirect

    session = get_session()
    try:
        rows = model_store.list_models(session)
        active = model_store.ensure_active(session)
        active_id = active.id if active else None
        items = []
        for row in rows:
            try:
                masked = crypto.mask_key(crypto.decrypt(row.api_key_encrypted))
            except crypto.CryptoError:
                masked = "（无法解密，请重填）"
            items.append(
                {
                    "id": row.id,
                    "name": row.name,
                    "api_url": row.api_url,
                    "model": row.model,
                    "model_type": row.model_type,
                    "runtime": row.runtime or models.MODEL_RUNTIME_CLOUD,
                    "context_window": row.context_window,
                    "max_tokens": row.max_tokens,
                    "temperature": row.temperature,
                    "req_timeout": row.req_timeout,
                    "is_active": row.is_active,
                    "masked_key": masked,
                }
            )
        editing = next((i for i in items if i["id"] == edit), None)
    finally:
        session.close()

    return web.render(
        request,
        "admin/models.html",
        active="admin",
        models=list(items),
        active_id=active_id,
        editing=editing,
        model_types=(
            (models.MODEL_TYPE_TEXT, "纯文本（无法读图片）"),
            (models.MODEL_TYPE_MULTIMODAL, "多模态（可读图片/扫描件）"),
        ),
        runtimes=(
            (models.MODEL_RUNTIME_LOCAL, "本地运行（内网，可用原文分析）"),
            (models.MODEL_RUNTIME_CLOUD, "云端运行（第三方，只能读脱敏文本）"),
        ),
    )


def _model_form_from(request_form) -> model_store.ModelForm:
    def num(key, default):
        raw = str(request_form.get(key, "") or "").strip()
        try:
            return float(raw) if "." in raw else int(raw)
        except ValueError:
            return default

    return model_store.clamp_form(
        name=str(request_form.get("name", "") or ""),
        api_url=str(request_form.get("api_url", "") or ""),
        model=str(request_form.get("model", "") or ""),
        model_type=str(request_form.get("model_type", "") or models.MODEL_TYPE_TEXT),
        context_window=num("context_window", 32768),
        max_tokens=num("max_tokens", 2048),
        temperature=num("temperature", 0.2),
        req_timeout=num("req_timeout", 180),
        runtime=str(request_form.get("runtime", "") or models.MODEL_RUNTIME_CLOUD),
    )


@router.post("/models/create")
async def models_create(request: Request):
    redirect = _guard(request)
    if redirect:
        return redirect
    form = await request.form()
    if not web.check_csrf(request, form.get("csrf_token", "")):
        response = RedirectResponse(url="/admin/models", status_code=303)
        web.add_flash(response, "页面已过期，请刷新重试。", "error")
        return response

    parsed = _model_form_from(form)
    api_key = str(form.get("api_key", "") or "").strip()
    session = get_session()
    try:
        row = model_store.create_model(
            session, parsed, crypto.encrypt(api_key) if api_key else ""
        )
        is_first = row.is_active
    finally:
        session.close()

    response = RedirectResponse(url="/admin/models", status_code=303)
    suffix = "（已自动激活，这是第一个模型）" if is_first else ""
    web.add_flash(response, f"已新增模型「{parsed.name}」{suffix}", "success")
    return response


@router.post("/models/{model_id}/update")
async def models_update(request: Request, model_id: int):
    redirect = _guard(request)
    if redirect:
        return redirect
    form = await request.form()
    if not web.check_csrf(request, form.get("csrf_token", "")):
        response = RedirectResponse(url="/admin/models", status_code=303)
        web.add_flash(response, "页面已过期，请刷新重试。", "error")
        return response

    parsed = _model_form_from(form)
    api_key = str(form.get("api_key", "") or "").strip()
    session = get_session()
    try:
        row = model_store.update_model(
            session, model_id, parsed, crypto.encrypt(api_key) if api_key else None
        )
        name = row.name if row else parsed.name
    finally:
        session.close()

    response = RedirectResponse(url="/admin/models", status_code=303)
    if row is None:
        web.add_flash(response, "模型不存在。", "error")
    else:
        web.add_flash(response, f"已保存模型「{name}」。", "success")
    return response


@router.post("/models/{model_id}/activate")
def models_activate(request: Request, model_id: int, csrf_token: str = Form(default="")):
    redirect = _guard(request)
    if redirect:
        return redirect
    response = RedirectResponse(url="/admin/models", status_code=303)
    if not web.check_csrf(request, csrf_token):
        web.add_flash(response, "页面已过期，请刷新重试。", "error")
        return response

    session = get_session()
    try:
        ok = model_store.activate_model(session, model_id)
        row = model_store.get_model(session, model_id)
        name = row.name if row else ""
    finally:
        session.close()

    if ok:
        web.add_flash(response, f"已激活模型「{name}」，新任务将使用它。", "success")
    else:
        web.add_flash(response, "模型不存在。", "error")
    return response


@router.post("/models/{model_id}/delete")
def models_delete(request: Request, model_id: int, csrf_token: str = Form(default="")):
    redirect = _guard(request)
    if redirect:
        return redirect
    response = RedirectResponse(url="/admin/models", status_code=303)
    if not web.check_csrf(request, csrf_token):
        web.add_flash(response, "页面已过期，请刷新重试。", "error")
        return response

    session = get_session()
    try:
        ok, message = model_store.delete_model(session, model_id)
    finally:
        session.close()

    web.add_flash(response, message, "success" if ok else "error")
    return response


# --------------------------------------------------------------------------- #
# 任务管理（删除：单条 / 批量）
# --------------------------------------------------------------------------- #
@router.get("/tasks", response_class=HTMLResponse)
def tasks_page(request: Request, status: str = ""):
    """后台任务管理：演示数据的删除入口（分析结果页对访客不提供删除）。"""
    redirect = _guard(request)
    if redirect:
        return redirect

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
        rows = session.scalars(query).all()
        items = []
        for t in rows:
            filenames = [a.filename for a in t.attachments]
            items.append(
                {
                    "id": t.id,
                    "title": t.title,
                    # 与结果列表同一套徽标口径，避免两处显示不一致
                    "count_badge": task_title_mod.count_badge(t.title, filenames),
                    "status": t.status,
                    "created_at": t.created_at,
                    "attachment_count": len(t.attachments),
                    "report_count": len(t.reports),
                    "deletable": t.status != models.TASK_RUNNING,
                    "tokens_used": t.tokens_used,
                }
            )
        failed_count = sum(1 for i in items if i["status"] == models.TASK_FAILED)
    finally:
        session.close()

    return web.render(
        request,
        "admin/tasks.html",
        active="admin",
        tasks=items,
        status_filter=status,
        failed_count=failed_count,
        status_text=TASK_STATUS_TEXT,
    )


@router.post("/tasks/delete")
async def tasks_delete(request: Request):
    """批量删除（表单里勾选多个）。``task_ids`` 同时接受单值与多值。"""
    redirect = _guard(request)
    if redirect:
        return redirect
    form = await request.form()
    if not web.check_csrf(request, form.get("csrf_token", "")):
        response = RedirectResponse(url="/admin/tasks", status_code=303)
        web.add_flash(response, "页面已过期，请刷新重试。", "error")
        return response

    raw_ids = form.getlist("task_ids")
    ids: list[int] = []
    for value in raw_ids:
        try:
            ids.append(int(str(value)))
        except (TypeError, ValueError):
            continue

    response = RedirectResponse(url="/admin/tasks", status_code=303)
    if not ids:
        web.add_flash(response, "没有选中任何任务。", "error")
        return response

    result = task_admin.delete_tasks(ids)
    web.add_flash(response, result.summary(), "success" if result.ok else "error")
    return response


@router.post("/tasks/{task_id}/delete")
def task_delete_one(request: Request, task_id: int, csrf_token: str = Form(default="")):
    """单条删除。"""
    redirect = _guard(request)
    if redirect:
        return redirect
    response = RedirectResponse(url="/admin/tasks", status_code=303)
    if not web.check_csrf(request, csrf_token):
        web.add_flash(response, "页面已过期，请刷新重试。", "error")
        return response

    result = task_admin.delete_tasks([task_id])
    web.add_flash(response, result.summary(), "success" if result.ok else "error")
    return response


@router.post("/tasks/delete-failed")
def tasks_delete_failed(request: Request, csrf_token: str = Form(default="")):
    """一键删除全部失败任务。"""
    redirect = _guard(request)
    if redirect:
        return redirect
    response = RedirectResponse(url="/admin/tasks", status_code=303)
    if not web.check_csrf(request, csrf_token):
        web.add_flash(response, "页面已过期，请刷新重试。", "error")
        return response

    result = task_admin.delete_all_failed()
    web.add_flash(response, result.summary(), "success" if result.ok else "error")
    return response


# --------------------------------------------------------------------------- #
# 提示词
# --------------------------------------------------------------------------- #
@router.get("/prompts", response_class=HTMLResponse)
def prompts_page(request: Request):
    redirect = _guard(request)
    if redirect:
        return redirect
    session = get_session()
    try:
        prompts = load_prompts(session)
        session.commit()
        items = [
            {
                "key": key,
                "title": prompts[key].title,
                "content": prompts[key].content,
                "enabled": prompts[key].enabled,
            }
            for key in (models.STAGE_SUMMARIZE, models.STAGE_LEGAL_BASIS, models.STAGE_STRATEGY)
        ]
    finally:
        session.close()
    return web.render(request, "admin/prompts.html", active="admin", prompts=items)


@router.post("/prompts")
async def prompts_save(request: Request):
    redirect = _guard(request)
    if redirect:
        return redirect

    form = await request.form()
    token = form.get("csrf_token", "")
    if not web.check_csrf(request, token):
        response = RedirectResponse(url="/admin/prompts", status_code=303)
        web.add_flash(response, "页面已过期，请刷新重试。", "error")
        return response

    session = get_session()
    try:
        rows = {p.key: p for p in session.scalars(select(models.PromptTemplate)).all()}
        for key in (models.STAGE_SUMMARIZE, models.STAGE_LEGAL_BASIS, models.STAGE_STRATEGY):
            content = form.get(f"content_{key}")
            if content is None:
                continue
            row = rows.get(key)
            if row is None:
                row = models.PromptTemplate(key=key, title=key, content="")
                session.add(row)
            row.content = str(content)
            row.enabled = form.get(f"enabled_{key}") == "on"
        session.commit()
    finally:
        session.close()

    response = RedirectResponse(url="/admin/prompts", status_code=303)
    web.add_flash(response, "提示词已保存，新任务将使用最新内容。", "success")
    return response


# --------------------------------------------------------------------------- #
# 脱敏规则（Markdown 编辑器）
# --------------------------------------------------------------------------- #
@router.get("/redaction", response_class=HTMLResponse)
def redaction_page(request: Request, preview: str = ""):
    redirect = _guard(request)
    if redirect:
        return redirect

    document = redact_rules.load_rules_document()
    parsed = redact_rules.parse_rules(document)
    preview_result = None
    if preview.strip():
        preview_result = _preview_document(document, preview)

    return web.render(
        request,
        "admin/redaction.html",
        active="admin",
        document=document,
        rules=[
            {
                "priority": r.priority,
                "kind": r.kind,
                "name": r.name,
                "pattern": r.pattern,
                "note": r.note,
                "line": r.line,
            }
            for r in parsed.rules
        ],
        errors=list(parsed.errors),
        rules_path=str(redact_rules.rules_path()),
        preview_text=preview,
        preview_result=preview_result,
    )


def _preview_document(document: str, sample: str) -> dict:
    from app.services import redact as redact_mod

    parsed = redact_rules.parse_rules(document)
    result = redact_mod.redact_text(sample, parsed.rules)
    return {
        "text": result.text,
        "items": [
            {"kind": i.kind, "placeholder": i.placeholder, "origin_snippet": i.origin_snippet}
            for i in result.items
        ],
        "errors": list(parsed.errors),
        "count": result.count,
    }


@router.post("/redaction")
async def redaction_save(request: Request):
    redirect = _guard(request)
    if redirect:
        return redirect

    form = await request.form()
    token = form.get("csrf_token", "")
    if not web.check_csrf(request, token):
        response = RedirectResponse(url="/admin/redaction", status_code=303)
        web.add_flash(response, "页面已过期，请刷新重试。", "error")
        return response

    action = form.get("action", "save")
    if action == "restore":
        from app.services.default_redaction_rules import RULES_MD

        redact_rules.rules_path().write_text(RULES_MD, encoding="utf-8")
        response = RedirectResponse(url="/admin/redaction", status_code=303)
        web.add_flash(response, "已恢复内置默认规则。", "success")
        return response

    document = str(form.get("document", ""))
    try:
        parsed = redact_rules.save_rules_document(document)
    except ValueError as exc:
        response = RedirectResponse(url="/admin/redaction", status_code=303)
        web.add_flash(response, f"保存失败：{exc}", "error")
        return response

    response = RedirectResponse(url="/admin/redaction", status_code=303)
    if parsed.errors:
        web.add_flash(
            response,
            f"已保存 {len(parsed.rules)} 条规则，但有 {len(parsed.errors)} 处问题被跳过，请查看下方提示。",
            "error",
        )
    else:
        web.add_flash(response, f"已保存，当前生效 {len(parsed.rules)} 条规则。", "success")
    return response


@router.post("/redaction/preview", response_class=HTMLResponse)
async def redaction_preview(request: Request):
    redirect = _guard(request)
    if redirect:
        return redirect
    form = await request.form()
    document = str(form.get("document", ""))
    sample = str(form.get("sample", ""))
    preview_result = _preview_document(document, sample) if sample.strip() else None
    parsed = redact_rules.parse_rules(document)
    return web.render(
        request,
        "admin/redaction.html",
        active="admin",
        document=document,
        rules=[
            {
                "priority": r.priority,
                "kind": r.kind,
                "name": r.name,
                "pattern": r.pattern,
                "note": r.note,
                "line": r.line,
            }
            for r in parsed.rules
        ],
        errors=list(parsed.errors),
        rules_path=str(redact_rules.rules_path()),
        preview_text=sample,
        preview_result=preview_result,
    )
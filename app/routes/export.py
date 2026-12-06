"""导出：ZIP（tasks.json + 报告 Markdown + 附件原件）、脱敏附件 ZIP（含三步分析 .docx）、
三阶段合并文档、单阶段 Markdown。"""

from __future__ import annotations

import io
import json
import re
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import Response, StreamingResponse
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app import models, settings
from app.database import get_session
from app.routes import web
from app.services import deidentify
from app.services import stance as stance_mod

router = APIRouter(prefix="/export")

STAGE_TITLES = {
    models.STAGE_SUMMARIZE: "一、案情与文件分析",
    models.STAGE_LEGAL_BASIS: "二、法规整理",
    models.STAGE_STRATEGY: "三、应诉思路",
}

DISCLAIMER = "本报告由系统基于脱敏后文本自动生成，为辅助分析结果，不构成法律意见，请结合原件人工复核。"


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() + "Z" if value else None


def _task_payload(task: models.Task) -> dict:
    return {
        "id": task.id,
        "title": task.title,
        "status": task.status,
        "created_at": _iso(task.created_at),
        "started_at": _iso(task.started_at),
        "finished_at": _iso(task.finished_at),
        "error": task.error,
        "note": task.note,
        "stance": stance_mod.normalize_stance(getattr(task, "stance", None)),
        "stance_label": stance_mod.stance_label(getattr(task, "stance", None)),
        "llm_model": task.llm_model,
        "tokens_used": task.tokens_used,
        "redaction_count": task.redaction_count,
        "client_ip": task.client_ip,
        "attachments": [
            {
                "id": a.id,
                "filename": a.filename,
                "size": a.size,
                "mime": a.mime,
                "extract_status": a.extract_status,
                "extract_error": a.extract_error,
                "page_count": a.page_count,
                "char_count": a.char_count,
                "stored_path": a.stored_path,
            }
            for a in task.attachments
        ],
        "redactions": [
            {
                "kind": r.kind,
                "placeholder": r.placeholder,
                "origin_snippet": r.origin_snippet,
            }
            for r in task.redactions
        ],
        "reports": [
            {"stage": r.stage, "markdown": r.markdown, "has_raw_json": bool(r.raw_json)}
            for r in task.reports
        ],
    }


def build_task_zip(task_ids: list[int] | None = None) -> bytes:
    """把任务导出为 ZIP 字节流。``task_ids=None`` 表示全部任务。

    一个压缩包给齐三样东西：分析报告（.docx）、上传原件、脱敏副本（``masked/``）。
    用户只需要下单一次，原件留在本地、脱敏件拿去外发。
    """
    session = get_session()
    try:
        query = (
            select(models.Task)
            .options(
                selectinload(models.Task.attachments),
                selectinload(models.Task.reports),
                selectinload(models.Task.redactions),
            )
            .order_by(models.Task.id)
        )
        if task_ids is not None:
            if not task_ids:
                query = query.where(models.Task.id.in_([-1]))
            else:
                query = query.where(models.Task.id.in_(task_ids))
        tasks = session.scalars(query).all()

        payloads = [_task_payload(t) for t in tasks]

        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
            manifest = {
                "exported_at": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
                "app": settings.APP_TITLE,
                "version": settings.VERSION,
                "task_count": len(tasks),
                "tasks": payloads,
                "notice": (
                    "报告基于脱敏后文本生成；人名、公司名已按拼音首字母替换（张三 → ZS、华南公司 → HNGS，"
                    "首字母相同追加 _A/_B 区分）。"
                    "附件为上传原件，含未脱敏的原始信息，请按保密要求保管。"
                ),
            }
            zf.writestr("tasks.json", json.dumps(manifest, ensure_ascii=False, indent=2))

            summaries: list[dict] = []

            for task in tasks:
                stance_label = stance_mod.stance_label(getattr(task, "stance", None))
                for report in task.reports:
                    title = STAGE_TITLES.get(report.stage, report.stage)
                    safe_title = title.replace("、", "_").replace(" ", "_")
                    zf.writestr(
                        f"reports/task_{task.id}_{report.stage}_{safe_title}.md",
                        f"# 任务 #{task.id}　{task.title}\n\n"
                        f"- 分析立场：{stance_label}\n\n"
                        f"## {title}\n\n{report.markdown}\n",
                    )

                # 三阶段合并的 Word：包里唯一的"成品报告"，用户解压后直接找得到。
                docx_name, docx_error = "", ""
                if task.reports:
                    docx_name = f"reports/task_{task.id}_{_safe_name(task.title)}_分析报告.docx"
                    try:
                        zf.writestr(
                            docx_name,
                            _build_combined_docx(_docx_snapshot(task), _report_pairs(task)),
                        )
                    except Exception as exc:  # noqa: BLE001 - 报告渲染失败不拖垮整个导出
                        docx_error = str(exc)
                        zf.writestr(
                            f"{docx_name}.ERROR.txt",
                            f"分析报告渲染失败：{exc}\n报告 Markdown 仍在 reports/ 目录下。",
                        )
                        docx_name = ""
                else:
                    docx_error = "该任务尚无分析结果"

                originals = 0
                for att in task.attachments:
                    if not att.stored_path:
                        continue
                    src = Path(att.stored_path)
                    if not src.exists():
                        zf.writestr(
                            f"attachments/task_{task.id}/{att.filename}.MISSING.txt",
                            "原件在导出时已不存在（可能被清理或 store_original 已关闭）。",
                        )
                        continue
                    try:
                        zf.write(src, f"attachments/task_{task.id}/{att.filename}")
                        originals += 1
                    except OSError as exc:
                        zf.writestr(
                            f"attachments/task_{task.id}/{att.filename}.READ_ERROR.txt",
                            f"读取原件失败：{exc}",
                        )

                # 脱敏副本同包给出：要外发给云端时只取 masked/ 目录即可。
                masked_count = 0
                masked_missing: list[str] = []
                for att in task.attachments:
                    masked_src = Path(att.masked_path) if att.masked_path else None
                    if masked_src is None or not masked_src.exists():
                        masked_missing.append(f"{att.filename}：{att.masked_error or '未生成脱敏副本'}")
                        continue
                    try:
                        zf.write(masked_src, f"masked/task_{task.id}/{_safe_zip_name(att.filename)}")
                        masked_count += 1
                    except OSError as exc:
                        masked_missing.append(f"{att.filename}：读取失败（{exc}）")

                summaries.append(
                    {
                        "id": task.id,
                        "title": task.title,
                        "report": docx_name,
                        "report_error": docx_error,
                        "originals": originals,
                        "masked": masked_count,
                        "masked_missing": masked_missing,
                    }
                )

            zf.writestr("导出说明.txt", _build_export_notice(summaries))
    finally:
        session.close()

    return buffer.getvalue()


def _build_export_notice(summaries: list[dict]) -> str:
    """包根目录的「导出说明.txt」：告诉使用者包里有什么、哪些没打进去。"""
    lines = [
        "导出说明",
        "",
        "本次导出一次给齐三样东西：",
        "1. 分析报告（.docx）：三步分析合并的 Word，见各任务的 reports/…_分析报告.docx；",
        "2. 上传原件：attachments/task_<编号>/ 下，含未脱敏的原始信息，只在本地使用，切勿外发；",
        "3. 脱敏附件：masked/task_<编号>/ 下，可提交给云端模型 / 在线 Agent 继续处理。",
        "",
        "脱敏口径：身份证、手机号、银行卡等替换为 [类型#序号] 占位符；",
        "人名替换为拼音首字母化名（张三 → ZS，首字母相同加 _A/_B）；",
        "地名、项目名称、公司名与当事人名称统一替换为 XXX（不保留拼音首字母），字段标签（甲方/工程地点…）保留。",
        "注意：脱敏件**仍属敏感信息**，请勿公开发布；图片无法自动脱敏。",
        f"导出时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
    ]
    for s in summaries:
        lines.append("")
        lines.append(f"任务 #{s['id']}　{s['title']}")
        if s["report"]:
            lines.append(f"- 分析报告：{s['report']}")
        else:
            lines.append(f"- 分析报告：未包含（{s['report_error'] or '该任务尚无分析结果'}）")
        lines.append(f"- 上传原件：{s['originals']} 个（attachments/task_{s['id']}/）")
        lines.append(f"- 脱敏附件：{s['masked']} 个（masked/task_{s['id']}/）")
        for miss in s["masked_missing"]:
            lines.append(f"  · 未生成脱敏副本：{miss}")
    return "\n".join(lines)


def _zip_response(data: bytes, filename: str) -> StreamingResponse:
    headers = {
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Content-Length": str(len(data)),
    }
    return StreamingResponse(io.BytesIO(data), media_type="application/zip", headers=headers)


@router.get("/zip")
def export_all(request: Request):
    data = build_task_zip(None)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return _zip_response(data, f"legal-review-all-{stamp}.zip")


@router.get("/task/{task_id}")
def export_task(request: Request, task_id: int):
    data = build_task_zip([task_id])
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    return _zip_response(data, f"legal-review-task-{task_id}-{stamp}.zip")


# 注意：本路由必须注册在 `/task/{task_id}/{stage}.md` **之前**。
# Starlette 按注册顺序匹配，否则 "combined" 会被当成 stage 吞掉。
@router.get("/task/{task_id}/combined.md")
def export_combined_markdown(task_id: int) -> Response:
    """三阶段合并导出为单个 Markdown 文档。"""
    task, reports = _load_task_bundle(task_id)
    if task is None:
        return Response("任务不存在", status_code=404, media_type="text/plain; charset=utf-8")
    if not reports:
        return Response("该任务尚无分析结果", status_code=404, media_type="text/plain; charset=utf-8")

    body = _build_combined_markdown(task, reports)
    filename = f"{_safe_name(task['title'])}_分析报告.md"
    return Response(
        body,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{_url_quote(filename)}"},
    )


# 注意：界面只保留「导出本任务数据（ZIP）」一个按钮，本路由**故意保留**为接口级兜底
# （需要"只发脱敏件、不带原件"时手敲该地址）。它不是死代码，勿当无用代码删除。
@router.get("/task/{task_id}/masked")
def export_task_masked_zip(task_id: int) -> Response:
    """导出**脱敏附件 + 三步分析结果（.docx）**的 ZIP，供用户提交给云端模型 / 在线 Agent。

    与 `/export/task/{id}` 的区别：**不含原件、不含 .md 报告**；三步分析结果在这里以 Word
    文档随附件一起给出，用户下载一次就同时拿到结论和可外发的材料。
    """
    data, missing = build_masked_zip(task_id)
    if data is None:
        return Response("任务不存在", status_code=404, media_type="text/plain; charset=utf-8")
    if not data:
        hint = "；".join(missing) if missing else "该任务没有可用的脱敏副本"
        return Response(hint, status_code=404, media_type="text/plain; charset=utf-8")

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    headers = {
        "Content-Disposition": f'attachment; filename="task-{task_id}-masked-{stamp}.zip"',
        "Content-Length": str(len(data)),
    }
    return StreamingResponse(io.BytesIO(data), media_type="application/zip", headers=headers)


@router.get("/task/{task_id}/masked/{attachment_id}")
def download_masked_attachment(task_id: int, attachment_id: int) -> Response:
    """下载单个附件的脱敏副本（结果页「下载脱敏件」按钮）。"""
    session = get_session()
    try:
        att = session.get(models.Attachment, attachment_id)
        if att is None or att.task_id != task_id:
            return Response("附件不存在", status_code=404, media_type="text/plain; charset=utf-8")
        stored = att.masked_path
        filename = deidentify.masked_name(att.filename)
        masked_error = att.masked_error
    finally:
        session.close()

    if not stored or not Path(stored).exists():
        return Response(
            f"该附件的脱敏副本不可用：{masked_error or '未生成'}",
            status_code=404,
            media_type="text/plain; charset=utf-8",
        )

    data = Path(stored).read_bytes()
    media = deidentify.masked_media_type(Path(stored))
    return Response(
        data,
        media_type=media,
        headers={
            # 文件名来自用户上传，可能含引号/换行 → 一律走 RFC 5987 编码，不回显原文
            "Content-Disposition": f"attachment; filename*=UTF-8''{_url_quote(filename)}"
        },
    )


def _safe_zip_name(filename: str) -> str:
    """ZIP 条目名净化：只取文件名部分，防止 ``../../x`` 之类的路径穿越。"""
    return Path(deidentify.masked_name(filename)).name or "附件"


def _combined_docx_bytes(task_id: int) -> bytes | None:
    """取任务的三步报告并渲染成 Word 字节流；任务不存在或尚无报告时返回 ``None``。"""
    task, reports = _load_task_bundle(task_id)
    if task is None or not reports:
        return None
    return _build_combined_docx(task, reports)


def build_masked_zip(task_id: int) -> tuple[bytes | None, list[str]]:
    """打包某任务的脱敏附件 + 三步分析结果（Word）。返回 ``(zip 字节, 缺失说明列表)``。

    任务不存在返回 ``(None, [])``；没有任何可用脱敏件时返回 ``(b"", 缺失说明)``。

    一个压缩包同时给到两样东西：``masked/`` 下的脱敏附件，和根目录的分析报告 .docx，
    用户下载一次就能把材料交给云端模型、又能自己留一份结论。
    ZIP 里带一份说明文件：告诉使用者这份材料是脱敏后的、以及哪些附件没能生成脱敏件。
    """
    session = get_session()
    try:
        task = session.get(
            models.Task, task_id, options=[selectinload(models.Task.attachments)]
        )
        if task is None:
            return None, []
        rows = [
            {
                "filename": a.filename,
                "masked_path": a.masked_path,
                "masked_error": a.masked_error,
                "extract_status": a.extract_status,
            }
            for a in task.attachments
        ]
        title = task.title
    finally:
        session.close()

    buffer = io.BytesIO()
    missing: list[str] = []
    written = 0
    report_name = f"{_safe_name(title)}_分析报告.docx"
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as zf:
        for row in rows:
            path = Path(row["masked_path"]) if row["masked_path"] else None
            if path is None or not path.exists():
                missing.append(f"{row['filename']}：{row['masked_error'] or '未生成脱敏副本'}")
                continue
            try:
                zf.write(path, f"masked/{_safe_zip_name(row['filename'])}")
                written += 1
            except OSError as exc:
                missing.append(f"{row['filename']}：读取失败（{exc}）")

        # 三步分析结果直接生成 .docx 放进同一个包：下载一次即得分析结论 + 脱敏附件。
        # 生成失败不拖累附件导出，只在说明文件里留痕（AGENTS.md §4 不静默丢弃）。
        report_ok = False
        report_error = "该任务尚未产出分析报告"
        if written:
            try:
                report_docx = _combined_docx_bytes(task_id)
            except Exception as exc:  # noqa: BLE001 - 导出不能因报告渲染失败而整体失败
                report_docx, report_error = None, f"渲染失败（{exc}）"
            if report_docx:
                zf.writestr(report_name, report_docx)
                report_ok, report_error = True, ""

        notice = [
            f"任务 #{task_id}　{title}",
            "",
            "本压缩包包含两部分：",
        ]
        if report_ok:
            notice.append(
                f"1. 分析结果：{report_name}"
                "——三步分析（案情与文件分析 → 法规整理 → 应诉思路）合并的 Word 文档；"
            )
        else:
            notice.append(f"1. 分析结果：未包含（{report_error}）")
        notice.extend(
            [
                "2. 脱敏附件：masked/ 目录下的脱敏副本；",
                "",
                "本次导出的是**脱敏后的附件副本**，用于提交给云端模型 / 在线 Agent 继续处理。",
                "脱敏口径：身份证、手机号、银行卡等替换为 [类型#序号] 占位符；",
                "人名替换为拼音首字母化名（张三 → ZS，首字母相同加 _A/_B）；",
                "地名、项目名称、公司名与当事人名称统一替换为 XXX（不保留拼音首字母），字段标签（甲方/工程地点…）保留。",
                "注意：脱敏件**仍属敏感信息**，请勿公开发布；图片无法自动脱敏。",
            ]
        )
        if missing:
            notice.append("")
            notice.append("以下附件未包含在本次导出中：")
            notice.extend(f"- {m}" for m in missing)
        zf.writestr("脱敏说明.txt", "\n".join(notice))

    if not written:
        return b"", missing
    return buffer.getvalue(), missing


@router.get("/task/{task_id}/{stage}.md")
def export_single_report(task_id: int, stage: str) -> Response:
    """单阶段 Markdown 直接下载，便于复制进办案文档。

    只接受三个已知阶段名，避免吞掉其它 `/task/{id}/{name}.md` 形式的路由。
    """
    if stage not in models.STAGES:
        return Response("报告不存在", status_code=404, media_type="text/plain; charset=utf-8")
    session = get_session()
    try:
        task = session.get(models.Task, task_id)
        if task is None:
            return Response("任务不存在", status_code=404, media_type="text/plain; charset=utf-8")
        report = next((r for r in task.reports if r.stage == stage), None)
        if report is None:
            return Response("报告不存在", status_code=404, media_type="text/plain; charset=utf-8")
        # 单阶段导出也要带立场：脱离系统单独传阅时，读者必须知道这份思路是站在哪边的。
        label = stance_mod.stance_label(getattr(task, "stance", None))
        body = (
            f"# 任务 #{task.id} {task.title}\n\n"
            f"- 分析立场：{label}\n\n"
            f"## {STAGE_TITLES.get(stage, stage)}\n\n{report.markdown}\n"
        )
    finally:
        session.close()
    return Response(
        body,
        media_type="text/markdown; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="task_{task_id}_{stage}.md"'},
    )


# --------------------------------------------------------------------------- #
# 三阶段合并导出（列表页「导出」按钮）
# --------------------------------------------------------------------------- #
def _report_pairs(task) -> list[tuple[str, str]]:
    """按固定阶段顺序取 ``(stage, markdown)``，只含实际产出的阶段。"""
    by_stage = {r.stage: r for r in task.reports}
    return [(s, (by_stage[s].markdown or "")) for s in models.STAGES if s in by_stage]


def _docx_snapshot(task) -> dict:
    """把 Task 取成普通值字典（会话关闭后仍可用于渲染 Word）。"""
    return {
        "id": task.id,
        "title": task.title,
        "status": task.status,
        "created_at": task.created_at,
        "finished_at": task.finished_at,
        "llm_model": task.llm_model,
        "tokens_used": task.tokens_used,
        "stance": stance_mod.normalize_stance(getattr(task, "stance", None)),
        "stance_label": stance_mod.stance_label(getattr(task, "stance", None)),
        "attachments": [(a.filename, a.extract_status, a.extract_error) for a in task.attachments],
    }


def _load_task_bundle(task_id: int):
    """取任务 + 其报告（按固定阶段顺序），找不到返回 (None, [])。"""
    session = get_session()
    try:
        task = session.get(
            models.Task,
            task_id,
            options=[selectinload(models.Task.reports), selectinload(models.Task.attachments)],
        )
        if task is None:
            return None, []
        # 会话关闭后懒加载不可用，这里取成普通值
        snapshot = _docx_snapshot(task)
        reports = _report_pairs(task)
        return snapshot, reports
    finally:
        session.close()


def _safe_name(text: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", text or "").strip()
    return (cleaned or "任务")[:60]


def _build_combined_markdown(task: dict, reports: list[tuple[str, str]]) -> str:
    """把三阶段拼成一份 Markdown 文档。"""
    lines = [
        f"# {task['title']}",
        "",
        f"- 任务编号：#{task['id']}",
        f"- 分析立场：{task.get('stance_label') or stance_mod.stance_label(task.get('stance'))}",
        f"- 提交时间：{task['created_at'].strftime('%Y-%m-%d %H:%M:%S') if task['created_at'] else '—'}",
        f"- 完成时间：{task['finished_at'].strftime('%Y-%m-%d %H:%M:%S') if task['finished_at'] else '—'}",
        f"- 使用模型：{task['llm_model'] or '—'}",
        f"- token 用量：{task['tokens_used']}",
        f"- 导出时间：{datetime.now().strftime('%Y-%m-%d %H:%M:%S')}",
        "",
        f"> {DISCLAIMER}",
        "",
    ]
    if task["attachments"]:
        lines.append("## 附件清单")
        lines.append("")
        for name, status, error in task["attachments"]:
            note = f"（{error}）" if error else ""
            lines.append(f"- {name}　状态：{status}{note}")
        lines.append("")
    if not reports:
        lines.append("> 该任务尚未产出任何阶段的分析结果。")
        return "\n".join(lines)

    for stage, body in reports:
        lines.extend([f"## {STAGE_TITLES.get(stage, stage)}", "", body.strip(), ""])
    return "\n".join(lines)


def _url_quote(text: str) -> str:
    from urllib.parse import quote

    return quote(text, safe="")


def _build_combined_docx(task: dict, reports: list[tuple[str, str]]) -> bytes:
    """把三阶段渲染成 Word 文档（标题分级 + 保留段落与列表）。

    Markdown 的语法在这里做**极简**处理：``#``/``##`` 转标题、``-`` 转列表、
    ``**粗体**`` 去标记保留文字。复杂表格不还原，避免引入不可控的排版错误。
    """
    import docx
    from docx.shared import Pt

    document = docx.Document()

    document.add_heading(task["title"] or f"任务 #{task['id']}", level=0)

    meta = document.add_paragraph()
    meta.add_run("任务编号：").bold = True
    meta.add_run(f"#{task['id']}　")
    meta.add_run("分析立场：").bold = True
    meta.add_run(f"{task.get('stance_label') or stance_mod.stance_label(task.get('stance'))}　")
    meta.add_run("使用模型：").bold = True
    meta.add_run(f"{task['llm_model'] or '—'}　")
    meta.add_run("完成时间：").bold = True
    meta.add_run(
        f"{task['finished_at'].strftime('%Y-%m-%d %H:%M:%S') if task['finished_at'] else '—'}"
    )

    note = document.add_paragraph()
    note_run = note.add_run(f"说明：{DISCLAIMER}")
    note_run.italic = True
    note_run.font.size = Pt(9)

    if task["attachments"]:
        document.add_heading("附件清单", level=1)
        for name, status, error in task["attachments"]:
            text = f"{name}　状态：{status}"
            if error:
                text += f"（{error}）"
            document.add_paragraph(text, style="List Bullet")

    for stage, body in reports:
        document.add_heading(STAGE_TITLES.get(stage, stage), level=1)
        for raw in body.splitlines():
            line = raw.rstrip()
            if not line.strip():
                continue
            if line.startswith("#"):
                level = min(len(line) - len(line.lstrip("#")), 4)
                document.add_heading(line.lstrip("#").strip(), level=min(level + 1, 4))
            elif line.lstrip().startswith(("- ", "* ")):
                cleaned = re.sub(r"\*\*(.+?)\*\*", r"\1", line.lstrip()[2:])
                document.add_paragraph(cleaned, style="List Bullet")
            elif line.startswith(">"):
                cleaned = re.sub(r"\*\*(.+?)\*\*", r"\1", line.lstrip("> ").strip())
                para = document.add_paragraph(cleaned)
                para.runs[0].italic = True if para.runs else None
            else:
                cleaned = re.sub(r"\*\*(.+?)\*\*", r"\1", line)
                document.add_paragraph(cleaned)

    buffer = io.BytesIO()
    document.save(buffer)
    return buffer.getvalue()


@router.get("/task/{task_id}/combined.docx")
def export_combined_docx(task_id: int) -> Response:
    """三阶段合并导出为 Word 文档。"""
    task, reports = _load_task_bundle(task_id)
    if task is None:
        return Response("任务不存在", status_code=404, media_type="text/plain; charset=utf-8")
    if not reports:
        return Response("该任务尚无分析结果", status_code=404, media_type="text/plain; charset=utf-8")

    data = _build_combined_docx(task, reports)
    filename = f"{_safe_name(task['title'])}_分析报告.docx"
    return Response(
        data,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{_url_quote(filename)}"},
    )
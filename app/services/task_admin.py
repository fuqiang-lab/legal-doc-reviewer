"""任务删除：单条与批量。

设计取舍：

* **正在运行的任务拒绝删除**——worker 线程持有该 task_id，中途删掉会让 pipeline
  往已不存在的行写进度/报告，抛 DetachedInstanceError 之类难以定位的异常。
  必须等它跑完（或失败）再删。
* **附件原件一并清理**。数据库有 ON DELETE CASCADE，但磁盘上的
  ``data/attachments/{task_id}/`` 不会自动消失；不清理会留下孤儿文件占用空间。
  清理失败**不回滚删除**——库里已经没了，留个空目录无害；只把失败原因返回给页面。
* 删除是硬删除，不可恢复。调用方（后台页面）负责二次确认。
"""

from __future__ import annotations

import shutil
from dataclasses import dataclass, field
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app import models, settings


@dataclass
class DeleteResult:
    deleted: list[int] = field(default_factory=list)
    skipped: list[tuple[int, str]] = field(default_factory=list)
    file_warnings: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return bool(self.deleted)

    def summary(self) -> str:
        parts: list[str] = []
        if self.deleted:
            parts.append(f"已删除 {len(self.deleted)} 个任务")
        if self.skipped:
            reasons = "、".join(f"#{tid}（{why}）" for tid, why in self.skipped)
            parts.append(f"跳过 {len(self.skipped)} 个：{reasons}")
        if self.file_warnings:
            parts.append("附件清理提示：" + "；".join(self.file_warnings))
        return "；".join(parts) or "没有可删除的任务"


def _remove_attachment_dir(task_id: int, result: DeleteResult) -> None:
    """删除 data/attachments/{task_id}/ 整个目录（含其中所有原件）。"""
    directory = settings.attachments_dir() / str(task_id)
    if not directory.exists():
        return
    try:
        shutil.rmtree(directory)
    except OSError as exc:
        result.file_warnings.append(f"#{task_id} 目录删除失败（{exc}）")


def delete_tasks(task_ids: list[int]) -> DeleteResult:
    """删除给定任务。不可删除的（运行中/不存在）记入 ``skipped``，其余照删。"""
    result = DeleteResult()
    if not task_ids:
        return result

    wanted = [int(t) for t in dict.fromkeys(task_ids)]  # 去重且保序
    session = settings_session()
    try:
        rows = session.scalars(
            select(models.Task)
            .options(
                selectinload(models.Task.attachments),
                selectinload(models.Task.reports),
                selectinload(models.Task.redactions),
            )
            .where(models.Task.id.in_(wanted))
        ).all()
        found = {row.id: row for row in rows}

        for tid in wanted:
            task = found.get(tid)
            if task is None:
                result.skipped.append((tid, "不存在"))
                continue
            if task.status == models.TASK_RUNNING:
                result.skipped.append((tid, "正在处理中，请等它结束再删除"))
                continue
            session.delete(task)
            result.deleted.append(tid)

        session.commit()
    finally:
        session.close()

    # 库已提交后再清理磁盘，避免"文件删了但事务回滚"的不一致
    for tid in result.deleted:
        _remove_attachment_dir(tid, result)
    return result


def settings_session():
    """延迟导入，避免 services 与 database 之间的循环依赖。"""
    from app.database import get_session

    return get_session()


def delete_all_failed() -> DeleteResult:
    """批量删除全部失败任务（后台常用操作）。"""
    session = settings_session()
    try:
        ids = list(
            session.scalars(
                select(models.Task.id).where(models.Task.status == models.TASK_FAILED)
            ).all()
        )
    finally:
        session.close()
    return delete_tasks(ids)


def orphan_attachment_dirs() -> list[Path]:
    """找出磁盘上存在、但数据库里已无对应任务的目录（运维自查用）。"""
    root = settings.attachments_dir()
    if not root.exists():
        return []
    session = settings_session()
    try:
        existing = set(session.scalars(select(models.Task.id)).all())
    finally:
        session.close()
    return [
        p
        for p in root.iterdir()
        if p.is_dir() and p.name.isdigit() and int(p.name) not in existing
    ]
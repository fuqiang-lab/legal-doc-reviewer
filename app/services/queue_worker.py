"""任务队列：FIFO 出队 + 线程池限并发。

需求里的「顺序提交给 LLM（可设置并发数量）」在这里统一成一个机制：
**任务按创建顺序 FIFO 出队，同时在跑的数量受 ``max_workers`` 限制**。

* ``max_workers=1`` → 严格串行（验收 A5）
* ``max_workers=4`` → 最多 4 个并发

用线程而非 asyncio：文档解析（PyMuPDF / python-docx / LibreOffice 子进程）全是阻塞 IO。

所有外部依赖可注入（``run_fn``、``call_llm_fn``、``soffice_path``），测试完全离线。
"""

from __future__ import annotations

import atexit
import queue
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable

from sqlalchemy import select

from app import database, models


@dataclass(frozen=True)
class TaskRunOutcome:
    ok: bool
    error: str = ""
    note: str = ""
    redaction_count: int = 0
    tokens_used: int = 0


# run_fn 签名：(task_id, session_factory) -> TaskRunOutcome
RunFn = Callable[[int, Callable], TaskRunOutcome]


def default_run_fn(task_id: int, session_factory) -> TaskRunOutcome:  # pragma: no cover - 生产路径
    """生产路径：调用真实 pipeline。"""
    from app.services.pipeline import run_pipeline

    result = run_pipeline(task_id, session_factory)
    return TaskRunOutcome(
        ok=result.ok,
        error=result.error,
        note="；".join(dict.fromkeys(result.notes))[:2000],
        redaction_count=result.redaction_count,
        tokens_used=result.tokens_used,
    )


class QueueWorker:
    """单例队列消费者。线程安全，可重复 ``start()`` / ``stop()``。"""

    def __init__(
        self,
        session_factory: Callable = database.get_session,
        run_fn: RunFn = default_run_fn,
        max_workers: int = 1,
        poll_timeout: float = 0.2,
    ) -> None:
        self._session_factory = session_factory
        self._run_fn = run_fn
        self._max_workers = max(1, int(max_workers))
        self._poll_timeout = poll_timeout

        self._queue: queue.Queue[int] = queue.Queue()
        self._executor: ThreadPoolExecutor | None = None
        self._dispatcher: threading.Thread | None = None
        self._running = False
        self._lock = threading.Lock()
        self._futures: dict[int, Future] = {}

        # 观测用：记录每个任务的开始/结束时刻，供并发测试与监控使用
        self._timeline: dict[int, tuple[float, float]] = {}
        self._timeline_lock = threading.Lock()

    # -- 生命周期 -------------------------------------------------------- #
    def start(self) -> None:
        with self._lock:
            if self._running:
                return
            self._running = True
            self._executor = ThreadPoolExecutor(
                max_workers=self._max_workers, thread_name_prefix="ldr-task"
            )
            self._dispatcher = threading.Thread(
                target=self._dispatch_loop, name="ldr-dispatcher", daemon=True
            )
            self._dispatcher.start()

    def stop(self, wait: bool = True) -> None:
        with self._lock:
            self._running = False
            dispatcher = self._dispatcher
            executor = self._executor
            self._dispatcher = None
            self._executor = None
        if dispatcher is not None:
            dispatcher.join(timeout=5)
        if executor is not None:
            executor.shutdown(wait=wait, cancel_futures=not wait)

    @property
    def running(self) -> bool:
        return self._running

    @property
    def max_workers(self) -> int:
        return self._max_workers

    def pending_count(self) -> int:
        return self._queue.qsize()

    def inflight_count(self) -> int:
        with self._timeline_lock:
            return sum(1 for start, end in self._timeline.values() if end == 0.0)

    # -- 配置 ------------------------------------------------------------ #
    def set_max_workers(self, value: int) -> None:
        """运行期改并发数：重启线程池与调度线程，已排队任务不丢。"""
        value = max(1, int(value))
        if value == self._max_workers:
            return
        was_running = self._running
        if was_running:
            self.stop(wait=True)
        self._max_workers = value
        if was_running:
            self.start()

    # -- 入队 ------------------------------------------------------------ #
    def enqueue(self, task_id: int) -> None:
        """入队。调用方负责先把 Task 置为 pending 并提交。"""
        self._queue.put(task_id)

    def recover_pending(self) -> int:
        """启动时把上次异常退出留下的 pending 任务重新入队。返回入队数量。"""
        session = self._session_factory()
        try:
            ids = [
                t.id
                for t in session.scalars(
                    select(models.Task)
                    .where(models.Task.status == models.TASK_PENDING)
                    .order_by(models.Task.created_at, models.Task.id)
                ).all()
            ]
        finally:
            session.close()
        for tid in ids:
            self.enqueue(tid)
        return len(ids)

    def timeline(self) -> dict[int, tuple[float, float]]:
        with self._timeline_lock:
            return dict(self._timeline)

    # -- 内部 ------------------------------------------------------------ #
    def _dispatch_loop(self) -> None:
        while self._running:
            try:
                task_id = self._queue.get(timeout=self._poll_timeout)
            except queue.Empty:
                continue
            executor = self._executor
            if executor is None:
                break
            with self._timeline_lock:
                self._timeline[task_id] = (time.monotonic(), 0.0)
            future = executor.submit(self._execute, task_id)
            self._futures[task_id] = future

    def _execute(self, task_id: int) -> None:
        session = self._session_factory()
        try:
            task = session.get(models.Task, task_id)
            if task is None:
                return
            if task.status not in (models.TASK_PENDING, models.TASK_FAILED, models.TASK_RUNNING):
                return
            task.status = models.TASK_RUNNING
            task.started_at = models.utcnow()
            task.error = None
            task.progress_mode = models.PROGRESS_EXTRACTING
            task.progress_percent = 2
            task.progress_text = "开始处理"
            session.commit()
        finally:
            session.close()

        try:
            outcome = self._run_fn(task_id, self._session_factory)
        except Exception as exc:  # noqa: BLE001 - 单任务崩溃不能拖垮 worker
            outcome = TaskRunOutcome(ok=False, error=f"任务执行异常：{type(exc).__name__}: {exc}")

        session = self._session_factory()
        try:
            task = session.get(models.Task, task_id)
            if task is not None:
                task.status = models.TASK_DONE if outcome.ok else models.TASK_FAILED
                task.finished_at = models.utcnow()
                task.error = None if outcome.ok else (outcome.error or "未知错误")
                if outcome.note:
                    task.note = outcome.note
                if outcome.redaction_count:
                    task.redaction_count = outcome.redaction_count
                if outcome.tokens_used:
                    task.tokens_used = outcome.tokens_used
                task.progress_mode = models.PROGRESS_FINISHED
                task.progress_percent = 100
                task.progress_text = "已完成" if outcome.ok else "失败"
                session.commit()
        finally:
            session.close()
            with self._timeline_lock:
                start = self._timeline.get(task_id, (0.0, 0.0))[0]
                self._timeline[task_id] = (start, time.monotonic())

    def retry(self, task_id: int) -> tuple[bool, str]:
        """把失败任务重新排队。返回 ``(是否成功, 说明)``。

        只允许重试 ``failed`` 状态：排队中/处理中的任务重复入队会导致同一任务
        被两个线程同时跑（脏写），已完成的再跑也没有意义。
        """
        session = self._session_factory()
        try:
            task = session.get(models.Task, task_id)
            if task is None:
                return False, "任务不存在。"
            if task.status != models.TASK_FAILED:
                label = {
                    models.TASK_PENDING: "排队中",
                    models.TASK_RUNNING: "处理中",
                    models.TASK_DONE: "已完成",
                }.get(task.status, task.status)
                return False, f"只有失败的任务可以重试（当前状态：{label}）。"
            task.status = models.TASK_PENDING
            task.error = None
            task.note = None
            task.started_at = None
            task.finished_at = None
            task.retry_count = (task.retry_count or 0) + 1
            task.progress_mode = models.PROGRESS_QUEUED
            task.progress_percent = 0
            task.progress_text = "重新排队中"
            session.commit()
        finally:
            session.close()
        self.enqueue(task_id)
        return True, "已重新排队。"


# --------------------------------------------------------------------------- #
# 进程级单例
# --------------------------------------------------------------------------- #
_worker: QueueWorker | None = None
_worker_lock = threading.Lock()


def get_worker() -> QueueWorker:
    global _worker
    with _worker_lock:
        if _worker is None:
            _worker = QueueWorker(max_workers=_configured_workers())
            atexit.register(stop_worker)
        return _worker


def _configured_workers() -> int:
    try:
        session = database.get_session()
        try:
            cfg = session.get(models.LLMSettings, 1)
            return max(1, int(cfg.max_workers)) if cfg else 1
        finally:
            session.close()
    except Exception:  # noqa: BLE001 - 库还没建时退回 1
        return 1


def start_worker() -> QueueWorker:
    worker = get_worker()
    worker.start()
    return worker


def stop_worker() -> None:
    global _worker
    with _worker_lock:
        if _worker is not None:
            _worker.stop(wait=False)
            _worker = None


def reset_worker() -> None:
    """测试辅助：丢弃全局实例。"""
    stop_worker()
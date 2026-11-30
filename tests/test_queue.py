"""队列与并发测试（验收 A5）。

A5 判定：``max_workers=1`` 两个任务执行时间不重叠；``=2`` 重叠。
用 sleep 1 秒的假任务验证，不触网、不耗 token，全程离线。
"""

from __future__ import annotations

import threading
import time

import pytest

from app import database, models
from app.services.queue_worker import QueueWorker, TaskRunOutcome


@pytest.fixture(autouse=True)
def _fresh_engine():
    database.reset_engine()
    database.init_db()
    yield
    database.reset_engine()


def make_task(title: str = "t") -> int:
    session = database.get_session()
    task = models.Task(title=title, status=models.TASK_PENDING)
    session.add(task)
    session.commit()
    tid = task.id
    session.close()
    return tid


def overlapping(a: tuple[float, float], b: tuple[float, float]) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def make_slow_run_fn(seconds: float = 1.0, record: list | None = None):
    """假任务：sleep 指定秒数；记录每次执行的起止时刻用于判定重叠。"""

    def _run(task_id: int, session_factory) -> TaskRunOutcome:
        started = time.monotonic()
        time.sleep(seconds)
        ended = time.monotonic()
        if record is not None:
            record.append((task_id, started, ended))
        return TaskRunOutcome(ok=True, note=f"模拟耗时 {seconds}s")

    return _run


def wait_until(predicate, timeout: float = 15.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


def finished_count(expected: int) -> bool:
    session = database.get_session()
    try:
        n = (
            session.query(models.Task)
            .filter(models.Task.status.in_([models.TASK_DONE, models.TASK_FAILED]))
            .count()
        )
        return n >= expected
    finally:
        session.close()


# --------------------------------------------------------------------------- #
# A5 核心
# --------------------------------------------------------------------------- #
def test_a5_serial_execution_does_not_overlap():
    record: list = []
    worker = QueueWorker(max_workers=1, run_fn=make_slow_run_fn(0.5, record))
    worker.start()
    try:
        t1, t2 = make_task("任务1"), make_task("任务2")
        worker.enqueue(t1)
        worker.enqueue(t2)
        assert wait_until(lambda: finished_count(2))
    finally:
        worker.stop()

    assert len(record) == 2
    a = (record[0][1], record[0][2])
    b = (record[1][1], record[1][2])
    assert not overlapping(a, b), f"max_workers=1 时不应重叠：{a} 与 {b}"


def test_a5_parallel_execution_overlaps():
    record: list = []
    worker = QueueWorker(max_workers=2, run_fn=make_slow_run_fn(0.5, record))
    worker.start()
    try:
        t1, t2 = make_task("任务1"), make_task("任务2")
        worker.enqueue(t1)
        worker.enqueue(t2)
        assert wait_until(lambda: finished_count(2))
    finally:
        worker.stop()

    assert len(record) == 2
    a = (record[0][1], record[0][2])
    b = (record[1][1], record[1][2])
    assert overlapping(a, b), f"max_workers=2 时应重叠：{a} 与 {b}"


def test_max_workers_three_limits_concurrency():
    active = {"now": 0, "peak": 0}
    lock = threading.Lock()

    def _run(task_id: int, session_factory) -> TaskRunOutcome:
        with lock:
            active["now"] += 1
            active["peak"] = max(active["peak"], active["now"])
        time.sleep(0.3)
        with lock:
            active["now"] -= 1
        return TaskRunOutcome(ok=True)

    worker = QueueWorker(max_workers=2, run_fn=_run)
    worker.start()
    try:
        for i in range(5):
            worker.enqueue(make_task(f"t{i}"))
        assert wait_until(lambda: finished_count(5))
    finally:
        worker.stop()
    assert active["peak"] <= 2, f"并发峰值不应超过 max_workers，实际 {active['peak']}"


# --------------------------------------------------------------------------- #
# FIFO 与状态流转
# --------------------------------------------------------------------------- #
def test_fifo_order_preserved():
    order: list[int] = []

    def _run(task_id: int, session_factory) -> TaskRunOutcome:
        order.append(task_id)
        return TaskRunOutcome(ok=True)

    worker = QueueWorker(max_workers=1, run_fn=_run)
    worker.start()
    try:
        ids = [make_task(f"t{i}") for i in range(4)]
        for tid in ids:
            worker.enqueue(tid)
        assert wait_until(lambda: finished_count(4))
    finally:
        worker.stop()
    assert order == ids, f"应按 FIFO 顺序执行，实际 {order}"


def test_task_status_and_timestamps_updated():
    worker = QueueWorker(max_workers=1, run_fn=lambda tid, sf: TaskRunOutcome(ok=True, tokens_used=42))
    worker.start()
    try:
        tid = make_task()
        worker.enqueue(tid)
        assert wait_until(lambda: finished_count(1))
    finally:
        worker.stop()

    session = database.get_session()
    task = session.get(models.Task, tid)
    assert task.status == models.TASK_DONE
    assert task.started_at is not None
    assert task.finished_at is not None
    assert task.error is None
    assert task.tokens_used == 42
    session.close()


def test_failed_task_marks_error():
    worker = QueueWorker(
        max_workers=1, run_fn=lambda tid, sf: TaskRunOutcome(ok=False, error="模型全挂")
    )
    worker.start()
    try:
        tid = make_task()
        worker.enqueue(tid)
        assert wait_until(lambda: finished_count(1))
    finally:
        worker.stop()

    session = database.get_session()
    task = session.get(models.Task, tid)
    assert task.status == models.TASK_FAILED
    assert "模型全挂" in (task.error or "")
    session.close()


def test_worker_survives_task_exception():
    """单任务抛异常不能拖垮 worker，后续任务仍需执行。"""
    calls: list[int] = []

    def _run(task_id: int, session_factory) -> TaskRunOutcome:
        calls.append(task_id)
        if len(calls) == 1:
            raise RuntimeError("模拟崩溃")
        return TaskRunOutcome(ok=True)

    worker = QueueWorker(max_workers=1, run_fn=_run)
    worker.start()
    try:
        first, second = make_task("会崩"), make_task("会成功")
        worker.enqueue(first)
        worker.enqueue(second)
        assert wait_until(lambda: finished_count(2))
    finally:
        worker.stop()

    assert len(calls) == 2
    session = database.get_session()
    assert session.get(models.Task, first).status == models.TASK_FAILED
    assert "模拟崩溃" in (session.get(models.Task, first).error or "")
    assert session.get(models.Task, second).status == models.TASK_DONE
    session.close()


def test_recover_pending_requeues_unfinished_tasks():
    pending_ids = [make_task(f"滞留{i}") for i in range(3)]
    done_id = make_task("已完成")
    session = database.get_session()
    session.get(models.Task, done_id).status = models.TASK_DONE
    session.commit()
    session.close()

    worker = QueueWorker(max_workers=1, run_fn=lambda tid, sf: TaskRunOutcome(ok=True))
    count = worker.recover_pending()
    assert count == 3, "应只恢复 pending 任务"
    assert worker.pending_count() == 3


def test_set_max_workers_restarts_pool():
    worker = QueueWorker(max_workers=1, run_fn=lambda tid, sf: TaskRunOutcome(ok=True))
    worker.start()
    try:
        assert worker.max_workers == 1
        worker.set_max_workers(3)
        assert worker.max_workers == 3
        assert worker.running
        tid = make_task()
        worker.enqueue(tid)
        assert wait_until(lambda: finished_count(1))
    finally:
        worker.stop()


def test_timeline_records_start_and_end():
    worker = QueueWorker(max_workers=1, run_fn=make_slow_run_fn(0.1))
    worker.start()
    try:
        tid = make_task()
        worker.enqueue(tid)
        assert wait_until(lambda: finished_count(1))
        assert wait_until(lambda: worker.timeline().get(tid, (0, 0))[1] > 0)
    finally:
        worker.stop()
    start, end = worker.timeline()[tid]
    assert end > start
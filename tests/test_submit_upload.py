"""提交页：连续上传（不覆盖已有文件）+ 已选文件可删除。

这两条是纯前端行为，无法用 TestClient 直接触发浏览器事件；
因此分两层保证：
1. 结构层：页面必须包含追加/删除所需的元素（「继续上传」文案锚点、删除按钮容器、汇总提示）；
2. 行为层：后端必须能在一次请求里接收多个文件（前端累加后就是这样发的）。
   再加一条真实 HTTP 多文件提交，确保「累加后的 FormData」这种形状服务端能收。
"""

from __future__ import annotations

import io
import zipfile

import pytest

from app import database, models

pytest.importorskip("httpx", reason="TestClient 需要 httpx")


@pytest.fixture()
def client(monkeypatch):
    from starlette.testclient import TestClient

    from app.main import create_app
    from app.services import queue_worker

    database.reset_engine()
    database.init_db()

    from conftest import seed_active_model

    session = database.get_session()
    seed_active_model(session)
    session.close()

    monkeypatch.setattr(queue_worker.QueueWorker, "__init__", _patched(queue_worker))
    monkeypatch.setattr(queue_worker, "_worker", None, raising=False)

    app = create_app()
    with TestClient(app) as c:
        yield c
    queue_worker.stop_worker()
    database.reset_engine()


def _patched(queue_worker):
    original = queue_worker.QueueWorker.__init__

    def patched_init(self, *args, **kwargs):
        kwargs["run_fn"] = lambda tid, sf: queue_worker.TaskRunOutcome(ok=True, note="假成功")
        kwargs.setdefault("max_workers", 1)
        original(self, *args, **kwargs)

    return patched_init


def csrf(client) -> str:
    client.get("/")
    return client.cookies.get("ldr_csrf", "")


def make_docx_bytes() -> bytes:
    """造一个最小可用 docx（python-docx 能打开）。"""
    from docx import Document

    buf = io.BytesIO()
    doc = Document()
    doc.add_paragraph("原告张三与被告李四合同纠纷。")
    doc.save(buf)
    return buf.getvalue()


# --------------------------------------------------------------------------- #
# 结构层：页面必须提供累加与删除所需的钩子
# --------------------------------------------------------------------------- #
def test_submit_page_has_continue_upload_anchor(client):
    """选完文件后入口文案要变成「继续上传」——文案必须由 JS 写入，且初始为「点击选择」。"""
    html = client.get("/").text
    assert 'id="pick-label"' in html, "选择入口需要 id，方便 JS 改文案"
    assert "点击选择" in html
    assert "继续上传" in html, "脚本里必须有「继续上传」这个文案"


def test_submit_page_has_per_file_delete_button(client):
    """每个已选文件都要有删除按钮。"""
    html = client.get("/").text
    assert "file-del" in html, "脚本里必须生成删除按钮"
    assert "从待提交列表中移除" in html, "删除按钮要有 title 提示"


def test_submit_page_accumulates_instead_of_overwriting(client):
    """核心断言：脚本不能再用 input.files 直接当数据源（那会被下次选择覆盖）。"""
    html = client.get("/").text
    # 自己维护数组
    assert "let selected = []" in html
    # 提交时手工构造 FormData 逐个 append，保留全部文件
    assert "fd.append('files', f, f.name)" in html
    # 关键：程序写入 input.files 不会进入原生提交，必须用 fetch
    assert "fetch(form.action" in html
    assert "e.preventDefault()" in html


def test_submit_page_shows_selected_summary(client):
    html = client.get("/").text
    assert 'id="dz-summary"' in html
    assert "已选择 " in html
    assert "还可添加" in html


def test_submit_page_rejects_duplicate_selection(client):
    """重复选同一个文件不应产生两条。"""
    html = client.get("/").text
    assert "keyOf" in html
    assert "seen.has(k)" in html


def test_submit_page_clears_native_input_after_pick(client):
    """清空原生 input，否则同一文件第二次选择不触发 change。"""
    html = client.get("/").text
    assert "input.value = ''" in html
    # 必须先取快照再清空，否则会丢掉刚选中的文件
    assert html.index("const picked = Array.from") < html.index("input.value = ''")


# --------------------------------------------------------------------------- #
# 行为层：后端一次能收多个文件（前端累加后的请求形状）
# --------------------------------------------------------------------------- #
def test_submit_accepts_multiple_files_in_one_request(client):
    token = csrf(client)
    resp = client.post(
        "/submit",
        data={"title": "多文件任务", "csrf_token": token},
        files=[
            ("files", ("起诉状.docx", make_docx_bytes(), "application/octet-stream")),
            ("files", ("证据一.docx", make_docx_bytes(), "application/octet-stream")),
            ("files", ("证据二.docx", make_docx_bytes(), "application/octet-stream")),
        ],
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text

    session = database.get_session()
    task = session.query(models.Task).order_by(models.Task.id.desc()).first()
    names = [a.filename for a in task.attachments]
    session.close()
    assert sorted(names) == sorted(["起诉状.docx", "证据一.docx", "证据二.docx"]), (
        f"应收到 3 个附件，实际 {names}"
    )


def test_submit_two_files_only_when_one_removed(client):
    """模拟「选了 3 个、删掉 1 个再提交」：服务端只应收到剩 2 个。"""
    token = csrf(client)
    resp = client.post(
        "/submit",
        data={"title": "删掉一个后提交", "csrf_token": token},
        files=[
            ("files", ("保留A.docx", make_docx_bytes(), "application/octet-stream")),
            ("files", ("保留B.docx", make_docx_bytes(), "application/octet-stream")),
        ],
        follow_redirects=False,
    )
    assert resp.status_code == 303

    session = database.get_session()
    task = session.query(models.Task).order_by(models.Task.id.desc()).first()
    count = len(task.attachments)
    session.close()
    assert count == 2
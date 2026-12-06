"""需求：后台删除任务（单条 / 批量）+ 分析结果表格布局。

删除的判定标准：
1. 库里任务及其子表（附件、报告、脱敏记录）全部消失；
2. 磁盘上的 attachments/{id}/ 目录一并清理；
3. **正在处理中的任务拒绝删除**（否则 worker 会往不存在的行写数据）；
4. 未登录 / CSRF 错误时不得删除任何东西。
"""

from __future__ import annotations

import pytest

from app import database, models
from app.services import task_admin

pytest.importorskip("httpx", reason="TestClient 需要 httpx")


@pytest.fixture()
def db():
    """只初始化数据库，供纯服务层测试使用（不起 HTTP 服务）。"""
    database.reset_engine()
    database.init_db()
    yield
    database.reset_engine()


@pytest.fixture()
def client(db, monkeypatch):
    from starlette.testclient import TestClient

    from app.main import create_app
    from app.services import queue_worker

    original_init = queue_worker.QueueWorker.__init__

    def patched_init(self, *args, **kwargs):
        kwargs["run_fn"] = lambda tid, sf: queue_worker.TaskRunOutcome(ok=True, note="假成功")
        kwargs.setdefault("max_workers", 1)
        original_init(self, *args, **kwargs)

    monkeypatch.setattr(queue_worker.QueueWorker, "__init__", patched_init)
    monkeypatch.setattr(queue_worker, "_worker", None, raising=False)

    app = create_app()
    with TestClient(app) as c:
        yield c
    queue_worker.stop_worker()
    database.reset_engine()


def csrf(client) -> str:
    client.get("/")
    return client.cookies.get("ldr_csrf", "")


def login(client) -> None:
    from app import auth

    resp = client.post(
        "/admin/login",
        data={"password": auth.admin_password(), "csrf_token": csrf(client)},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text


def make_task_with_files(status: str = models.TASK_DONE, title: str = "待删任务") -> int:
    """建一个带附件原件、报告、脱敏记录的任务。"""
    from app import settings

    session = database.get_session()
    task = models.Task(title=title, status=status)
    session.add(task)
    session.commit()
    tid = task.id

    directory = settings.attachments_dir() / str(tid)
    directory.mkdir(parents=True, exist_ok=True)
    file = directory / "起诉状.docx"
    file.write_bytes(b"fake docx content")

    session.add(
        models.Attachment(task_id=tid, filename="起诉状.docx", stored_path=str(file), size=17)
    )
    session.add(models.Report(task_id=tid, stage=models.STAGE_SUMMARIZE, markdown="摘要内容"))
    session.add(
        models.RedactionRecord(task_id=tid, kind="身份证", placeholder="[身份证#1]", origin_snippet="110")
    )
    session.commit()
    session.close()
    return tid


# --------------------------------------------------------------------------- #
# 服务层
# --------------------------------------------------------------------------- #
def test_delete_single_task_removes_db_rows_and_files(db):
    tid = make_task_with_files()
    from app import settings

    directory = settings.attachments_dir() / str(tid)
    assert directory.exists()

    result = task_admin.delete_tasks([tid])

    assert result.deleted == [tid]
    assert result.skipped == []
    assert not directory.exists(), "附件目录必须一并清理"

    session = database.get_session()
    assert session.get(models.Task, tid) is None
    assert session.query(models.Attachment).filter_by(task_id=tid).count() == 0
    assert session.query(models.Report).filter_by(task_id=tid).count() == 0
    assert session.query(models.RedactionRecord).filter_by(task_id=tid).count() == 0
    session.close()


def test_delete_refuses_running_task(db):
    tid = make_task_with_files(status=models.TASK_RUNNING, title="正在跑")
    result = task_admin.delete_tasks([tid])

    assert result.deleted == []
    assert result.skipped and result.skipped[0][0] == tid
    assert "正在处理中" in result.skipped[0][1]

    session = database.get_session()
    assert session.get(models.Task, tid) is not None, "运行中的任务必须保留"
    session.close()


def test_batch_delete_mixed_tasks(db):
    keep = make_task_with_files(status=models.TASK_RUNNING, title="运行中")
    a = make_task_with_files(title="可删A")
    b = make_task_with_files(title="可删B")

    result = task_admin.delete_tasks([a, b, keep, 999999])

    assert sorted(result.deleted) == sorted([a, b])
    skipped_ids = {tid for tid, _ in result.skipped}
    assert skipped_ids == {keep, 999999}

    session = database.get_session()
    assert session.get(models.Task, a) is None
    assert session.get(models.Task, b) is None
    assert session.get(models.Task, keep) is not None
    session.close()


def test_delete_deduplicates_ids(db):
    tid = make_task_with_files()
    result = task_admin.delete_tasks([tid, tid, tid])
    assert result.deleted == [tid]
    assert result.skipped == []


def test_delete_empty_list_is_noop():
    result = task_admin.delete_tasks([])
    assert result.deleted == []
    assert result.ok is False


def test_delete_all_failed(db):
    make_task_with_files(status=models.TASK_DONE, title="成功的不删")
    f1 = make_task_with_files(status=models.TASK_FAILED, title="失败1")
    f2 = make_task_with_files(status=models.TASK_FAILED, title="失败2")

    result = task_admin.delete_all_failed()
    assert sorted(result.deleted) == sorted([f1, f2])

    session = database.get_session()
    assert session.query(models.Task).filter_by(status=models.TASK_FAILED).count() == 0
    assert session.query(models.Task).filter_by(status=models.TASK_DONE).count() == 1
    session.close()


def test_orphan_dirs_detected(db):
    """磁盘有目录但库里没任务 → 能被自查出来（说明清理逻辑覆盖了这种情况）。"""
    from app import settings

    orphan = settings.attachments_dir() / "8888"
    orphan.mkdir(parents=True, exist_ok=True)

    assert orphan in task_admin.orphan_attachment_dirs()

    # 删除一个真实任务后，它的目录不应残留成孤儿
    tid = make_task_with_files()
    task_admin.delete_tasks([tid])
    remaining = {p.name for p in task_admin.orphan_attachment_dirs()}
    assert str(tid) not in remaining


# --------------------------------------------------------------------------- #
# HTTP 层
# --------------------------------------------------------------------------- #
def test_tasks_page_requires_login(client):
    resp = client.get("/admin/tasks", follow_redirects=False)
    assert resp.status_code == 303
    assert "/admin/login" in resp.headers["location"]


def test_tasks_page_lists_tasks(client):
    login(client)
    tid = make_task_with_files(title="列表里的任务")
    html = client.get("/admin/tasks").text

    assert "任务管理" in html
    assert "列表里的任务" in html
    assert f"/admin/tasks/{tid}/delete" in html
    assert 'name="task_ids"' in html


def test_tasks_page_disables_running_task_checkbox(client):
    login(client)
    running = make_task_with_files(status=models.TASK_RUNNING, title="运行中任务")
    done = make_task_with_files(title="完成任务")

    html = client.get("/admin/tasks").text
    # 运行中：删除按钮是灰的，勾选框被禁用
    assert f"/admin/tasks/{running}/delete" not in html
    assert "正在处理中，不能删除" in html
    assert f"/admin/tasks/{done}/delete" in html


def test_single_delete_button_not_blocked_by_bulk_check(client):
    """单条删除不应要求勾选：行内按钮通过 formaction 提交同一表单，
    批量校验必须按提交按钮区分，否则单条删除会被「请先勾选」拦下。"""
    login(client)
    make_task_with_files(title="单条删除任务")

    html = client.get("/admin/tasks").text
    # 表单上不再挂无差别的 onsubmit 校验
    assert 'id="bulk-form"\n      onsubmit' not in html
    assert "confirmBulk()" not in html
    assert "e.submitter" in html
    assert "e.preventDefault()" in html


def test_delete_one_via_http(client):
    login(client)
    tid = make_task_with_files()

    resp = client.post(
        f"/admin/tasks/{tid}/delete",
        data={"csrf_token": csrf(client)},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "已删除 1 个任务" in resp.text

    session = database.get_session()
    assert session.get(models.Task, tid) is None
    session.close()


def test_batch_delete_via_http(client):
    login(client)
    a = make_task_with_files(title="批量A")
    b = make_task_with_files(title="批量B")

    resp = client.post(
        "/admin/tasks/delete",
        data={"csrf_token": csrf(client), "task_ids": [str(a), str(b)]},
        follow_redirects=True,
    )
    assert "已删除 2 个任务" in resp.text

    session = database.get_session()
    assert session.get(models.Task, a) is None
    assert session.get(models.Task, b) is None
    session.close()


def test_batch_delete_without_selection(client):
    login(client)
    resp = client.post(
        "/admin/tasks/delete",
        data={"csrf_token": csrf(client)},
        follow_redirects=True,
    )
    assert "没有选中任何任务" in resp.text


def test_delete_requires_csrf(client):
    login(client)
    tid = make_task_with_files()

    resp = client.post(
        f"/admin/tasks/{tid}/delete",
        data={"csrf_token": "bogus"},
        follow_redirects=True,
    )
    assert "页面已过期" in resp.text

    session = database.get_session()
    assert session.get(models.Task, tid) is not None, "CSRF 失败不得删除"
    session.close()


def test_delete_failed_button(client):
    login(client)
    f1 = make_task_with_files(status=models.TASK_FAILED, title="失败任务X")
    html = client.get("/admin/tasks").text
    assert "/admin/tasks/delete-failed" in html
    assert "清理全部失败任务" in html

    resp = client.post(
        "/admin/tasks/delete-failed",
        data={"csrf_token": csrf(client)},
        follow_redirects=True,
    )
    assert "已删除 1 个任务" in resp.text
    session = database.get_session()
    assert session.get(models.Task, f1) is None
    session.close()


def test_tasks_page_status_filter(client):
    login(client)
    make_task_with_files(status=models.TASK_DONE, title="已完成任务")
    make_task_with_files(status=models.TASK_FAILED, title="失败任务")

    html = client.get("/admin/tasks?status=failed").text
    assert "失败任务" in html
    assert "已完成任务" not in html


def test_delete_task_removes_from_results_list(client):
    login(client)
    tid = make_task_with_files(title="将被删除的任务")
    assert "将被删除的任务" in client.get("/results").text

    client.post(f"/admin/tasks/{tid}/delete", data={"csrf_token": csrf(client)},
                follow_redirects=False)
    assert "将被删除的任务" not in client.get("/results").text


# --------------------------------------------------------------------------- #
# 分析结果表格布局
# --------------------------------------------------------------------------- #
def test_results_table_uses_fixed_layout(client):
    """案件名称列必须可收缩，不能把其它列挤到换行。"""
    login(client)
    make_task_with_files(title="这是一个特别特别长的案件名称用来测试列宽是否会挤爆其它单元格布局")

    html = client.get("/results").text
    assert 'class="table table-results"' in html, "结果表需要专用类名来固定布局"
    assert "<colgroup>" in html
    assert 'class="w-title"' in html
    # 时间与耗时不允许换行
    assert html.count("nowrap") >= 2


def test_long_title_is_truncated_not_wrapped(client):
    login(client)
    long_title = "超长案件名称" * 20
    make_task_with_files(title=long_title)

    html = client.get("/results").text
    assert 'class="title-link"' in html
    assert f'title="{long_title}"' in html, "截断后必须用 title 属性保留全文"


def test_css_defines_column_widths():
    from app.routes import STATIC_DIR

    css = (STATIC_DIR / "css" / "style.css").read_text(encoding="utf-8")
    assert ".table-results" in css
    assert "table-layout: fixed" in css
    assert ".w-title" in css
    assert ".title-link" in css
    assert ".nowrap" in css
    # 窄屏必须横向滚动，绝不能退回 table-layout: auto
    # （自动布局下浏览器按最小内容宽度分配，案件名称会被压成一字一行）
    assert "@media (max-width: 1100px)" not in css
    # 表格必须有最小宽度（增删列时数值会变，这里只要求存在且够宽），
    # 配合 table-layout: fixed 让窄屏走横向滚动而不是压缩列
    rule = css[css.index(".table-results {") : css.index(".table-results {") + 400]
    import re

    match = re.search(r"min-width:\s*(\d+)px", rule)
    assert match, "结果表必须设 min-width"
    assert int(match.group(1)) >= 1120, "结果表最小宽度不得低于原有布局"
    assert ".table-scroll" in css


def test_results_table_wrapped_in_scroll_container(client):
    login(client)
    make_task_with_files(title="滚动容器内的任务")
    html = client.get("/results").text
    assert '<div class="table-scroll">' in html
    # 表格必须在滚动容器内部
    assert html.index('class="table-scroll"') < html.index('class="table table-results"')


# --------------------------------------------------------------------------- #
# 页面自适应铺满：内容区不得有宽度上限
# --------------------------------------------------------------------------- #
def _content_rule(css: str) -> str:
    import re

    match = re.search(r"^\.content\s*\{([^}]*)\}", css, re.MULTILINE)
    assert match, "样式表里找不到 .content 规则"
    return match.group(1)


def test_content_area_has_no_max_width():
    """内容区必须随视口铺满；加回 max-width 会让宽屏右侧留白（用户报告的问题）。"""
    from app.routes import STATIC_DIR

    css = (STATIC_DIR / "css" / "style.css").read_text(encoding="utf-8")
    body = _content_rule(css)

    assert "max-width" not in body, f".content 不得限制最大宽度：{body.strip()}"
    # 仍必须是弹性子项，否则宽度由内容决定反而更窄
    assert "flex: 1" in body
    # min-width: 0 不能丢，否则宽表格会把整页撑出横向滚动
    assert "min-width: 0" in body


def test_all_pages_share_the_responsive_layout(client):
    """所有页面都继承 base.html 的 .layout / .content，改一处即全局生效。"""
    login(client)
    make_task_with_files(title="布局检查任务")
    tid = database.get_session().query(models.Task.id).first()[0]

    pages = [
        "/",
        "/results",
        f"/results/{tid}",
        "/admin",
        "/admin/models",
        "/admin/tasks",
        "/admin/prompts",
        "/admin/redaction",
    ]
    for path in pages:
        html = client.get(path).text
        assert '<div class="layout">' in html, f"{path} 缺少 .layout"
        assert '<main class="content">' in html, f"{path} 缺少 .content"
        # 不得有内联宽度把页面钉死
        assert 'style="width: 1180px"' not in html, f"{path} 存在写死宽度"


def test_grid_columns_are_auto_fit():
    """两列表单在超宽屏上要自动分栏，不能固定 1fr 1fr 拉成两条超长行。"""
    from app.routes import STATIC_DIR

    css = (STATIC_DIR / "css" / "style.css").read_text(encoding="utf-8")
    assert "repeat(auto-fit, minmax(340px, 1fr))" in css
    # 窄屏兜底仍在
    assert "@media (max-width: 900px)" in css


def test_filter_row_does_not_squeeze_controls():
    """工具栏里的按钮/下拉不得被 flex 压成多行文字（曾出现「筛/选」「导出全/部」）。"""
    from app.routes import STATIC_DIR

    css = (STATIC_DIR / "css" / "style.css").read_text(encoding="utf-8")
    assert ".inline-filter .ghost" in css, "链接样式的按钮也要禁止收缩"
    assert "white-space: nowrap" in css
    # select 有全局 width:100%，筛选行里必须覆盖掉
    assert "max-width: 12rem" in css


def test_meta_grid_is_responsive():
    from app.routes import STATIC_DIR

    css = (STATIC_DIR / "css" / "style.css").read_text(encoding="utf-8")
    assert "repeat(auto-fit, minmax(150px, 1fr))" in css, "详情页信息栅格要随宽度自动分栏"
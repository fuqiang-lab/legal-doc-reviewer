"""任务标题推导：用户填写优先 → 第一个附件名 → 分析任务 #编号。

纯函数单测不建库；末段再走一遍真实提交接口，确保服务端真的按这个优先级落库。
"""

from __future__ import annotations

import io

import pytest

from app.services.task_title import (
    AUTO_BASE_MAX,
    COUNT_BADGE_CAP,
    ELLIPSIS,
    TITLE_MAX,
    count_badge,
    derive_title,
    filename_to_title,
    shorten_for_auto_title,
    title_parts,
    truncate_title,
)

# --------------------------------------------------------------------------- #
# 文件名 → 标题
# --------------------------------------------------------------------------- #
def test_filename_drops_extension():
    assert filename_to_title("起诉状.docx") == "起诉状"
    assert filename_to_title("借款合同.pdf") == "借款合同"
    assert filename_to_title("证据照片.png") == "证据照片"


def test_filename_drops_only_last_extension():
    """`合同.final.docx` 只去掉 .docx，`.final` 是用户命名的一部分。"""
    assert filename_to_title("合同.final.docx") == "合同.final"


def test_filename_drops_duplicate_suffix():
    assert filename_to_title("起诉状_2.docx") == "起诉状"
    assert filename_to_title("起诉状(3).docx") == "起诉状"
    assert filename_to_title("起诉状（2）.docx") == "起诉状"


def test_filename_keeps_real_sequence_numbers():
    """真实编号不能当成重名后缀删掉，否则「证据一/证据二」会撞成同一个标题。"""
    assert filename_to_title("证据一.docx") == "证据一"
    assert filename_to_title("2024年合同.docx") == "2024年合同"
    assert filename_to_title("起诉状-终稿.docx") == "起诉状-终稿"


def test_filename_empty_returns_empty_string():
    """取不出名字时返回空串，由调用方退到编号——不要在这里编一个假名字。"""
    assert filename_to_title("") == ""
    assert filename_to_title(None) == ""
    assert filename_to_title("   ") == ""


def test_filename_strips_client_path():
    """浏览器可能带完整路径（老 IE），只取文件名。"""
    assert filename_to_title("C:\\Users\\a\\起诉状.docx") == "起诉状"


# --------------------------------------------------------------------------- #
# 优先级
# --------------------------------------------------------------------------- #
def test_user_title_wins():
    assert derive_title("（2024）津0112民初1号", ["起诉状.docx"]) == "（2024）津0112民初1号"


def test_user_title_has_no_count_suffix():
    """手填案号不加「等 N 份」：附在案号后面像文件名，反而不可读。"""
    assert derive_title("某公司买卖合同纠纷", ["a.docx", "b.docx"]) == "某公司买卖合同纠纷"


def test_falls_back_to_first_filename():
    """份数不再拼进标题字符串（改由徽标显示），标题就是第一个附件名。"""
    assert derive_title("", ["起诉状.docx", "证据一.docx"]) == "起诉状"
    assert derive_title("   ", ["起诉状.docx"]) == "起诉状"


def test_single_file_has_no_count_suffix():
    assert derive_title("", ["起诉状.docx"]) == "起诉状"


def test_count_suffix_marks_multiple_files():
    """一眼能看出是多文件任务：标题文本不同，份数由 title_parts 拆出。"""
    parts = title_parts("", ["起诉状.docx", "证据一.docx", "证据二.docx"])
    assert parts.text == "起诉状"
    assert parts.count == 3
    assert parts.count_badge == "3 份"


def test_no_filename_returns_empty_for_caller_fallback():
    assert derive_title("", []) == ""
    assert derive_title("", ["", "  "]) == ""


def test_long_filename_stays_within_column_limit():
    """标题文本本身不得超 200 字（Task.title 是 String(200)）。"""
    title = derive_title("", ["长" * 300 + ".docx", "b.docx"])
    assert len(title) <= TITLE_MAX
    assert title == "长" * AUTO_BASE_MAX + ELLIPSIS


# --------------------------------------------------------------------------- #
# 超长名收成「前 20 字…」（保证列表列里看得见「等 N 份」）
# --------------------------------------------------------------------------- #
def test_short_name_is_not_touched():
    """20 字以内不截断，也不要出现多余的省略号。"""
    assert shorten_for_auto_title("起诉状") == "起诉状"
    assert shorten_for_auto_title("长" * AUTO_BASE_MAX) == "长" * AUTO_BASE_MAX


def test_long_name_is_cut_to_20_with_ellipsis():
    # 「某项目二号楼土建工程施工合同补充协议附件」恰好 20 字，不算越界；
    # 再加一个「一」变成 21 字，才该掉到「前 20 字…」。
    exact = "某项目二号楼土建工程施工合同补充协议附件"
    assert len(exact) == AUTO_BASE_MAX
    assert shorten_for_auto_title(exact) == exact

    over = exact + "一"
    out = shorten_for_auto_title(over)
    assert out == exact + ELLIPSIS
    assert len(out) == AUTO_BASE_MAX + len(ELLIPSIS)


def test_auto_title_truncates_long_name():
    """超长自动名收成「前 20 字…」，给徽标留出横向空间。"""
    over = "某项目二号楼土建工程施工合同补充协议附件一"
    parts = title_parts("", [over + ".docx", "证据一.docx"])
    assert parts.base == "某项目二号楼土建工程施工合同补充协议附件" + ELLIPSIS
    assert parts.count == 2
    assert parts.count_badge == "2 份"


def test_user_typed_long_title_is_not_ellipsized():
    """用户手填的内容原样保存，只按列宽 200 截断，不替他加省略号。"""
    typed = "某" * 60
    assert derive_title(typed, ["起诉状.docx"]) == typed


def test_long_name_without_extension_still_shortened():
    assert shorten_for_auto_title(filename_to_title("长" * 100 + ".pdf")).endswith(ELLIPSIS)


# --------------------------------------------------------------------------- #
# 份数徽标
# --------------------------------------------------------------------------- #
def test_badge_text():
    assert title_parts("", ["a.docx"]).count_badge == ""
    assert title_parts("", ["a.docx", "b.docx"]).count_badge == "2 份"
    assert title_parts("", [f"{i}.docx" for i in range(20)]).count_badge == f"{COUNT_BADGE_CAP}+ 份"


def test_badge_hidden_for_user_typed_title():
    """手填案号不挂份数徽标：它不是从附件名推出来的。"""
    assert title_parts("（2024）津0112民初1号", ["a.docx", "b.docx"]).count_badge == ""


def test_count_badge_from_stored_title():
    """列表页只有库里的标题 + 附件列表，要能据此复原徽标。"""
    names = ["起诉状.docx", "证据一.docx", "证据二.docx"]
    assert count_badge(derive_title("", names), names) == "3 份"


def test_count_badge_absent_for_single_file():
    assert count_badge("起诉状", ["起诉状.docx"]) == ""


def test_count_badge_absent_for_legacy_or_typed_title():
    """手填标题、或旧版带「等 N 份」的历史标题，都不再画徽标。"""
    names = ["起诉状.docx", "证据一.docx"]
    assert count_badge("（2024）津0112民初1号", names) == ""
    # 旧版标题以「 等2份」结尾，与新规则不同，不应再叠一个徽标
    assert count_badge("起诉状 等2份", names) == ""


def test_truncate_title_caps_at_column_limit():
    assert len(truncate_title("长" * 500)) == TITLE_MAX
    assert truncate_title("  起诉状  ") == "起诉状"
    assert truncate_title(None) == ""


# --------------------------------------------------------------------------- #
# 路由层：服务端真的按这个优先级落库
# --------------------------------------------------------------------------- #
pytest.importorskip("httpx", reason="TestClient 需要 httpx")


@pytest.fixture()
def client(monkeypatch):
    from starlette.testclient import TestClient

    from app import database
    from app.main import create_app
    from app.services import queue_worker

    database.reset_engine()
    database.init_db()

    from conftest import seed_active_model

    session = database.get_session()
    seed_active_model(session)
    session.close()

    original = queue_worker.QueueWorker.__init__

    def patched_init(self, *args, **kwargs):
        kwargs["run_fn"] = lambda tid, sf: queue_worker.TaskRunOutcome(ok=True, note="假成功")
        kwargs.setdefault("max_workers", 1)
        original(self, *args, **kwargs)

    monkeypatch.setattr(queue_worker.QueueWorker, "__init__", patched_init)
    monkeypatch.setattr(queue_worker, "_worker", None, raising=False)

    app = create_app()
    with TestClient(app) as c:
        # 限流器是模块级单例、按 IP 计数，而 TestClient 的 client.host 恒为
        # "testclient"；同一进程里跑多个「会提交」的用例会互相累计到 429。
        # 每个用例开始前清零，使限流本身不被这些用例意外触发。
        from app.routes import web as web_mod

        web_mod.submit_limiter.reset()
        yield c
    queue_worker.stop_worker()
    database.reset_engine()


def _docx_bytes() -> bytes:
    from docx import Document

    buf = io.BytesIO()
    doc = Document()
    doc.add_paragraph("原告张三与被告李四合同纠纷。")
    doc.save(buf)
    return buf.getvalue()


def _csrf(client) -> str:
    client.get("/")
    return client.cookies.get("ldr_csrf", "")


def _submit(client, title: str, names: list[str]):
    from app import database, models

    payload = _docx_bytes()
    token = _csrf(client)
    resp = client.post(
        "/submit",
        data={"title": title, "csrf_token": token},
        files=[("files", (n, payload, "application/octet-stream")) for n in names],
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    session = database.get_session()
    try:
        task = session.query(models.Task).order_by(models.Task.id.desc()).first()
        return task.title
    finally:
        session.close()


def test_submit_uses_first_attachment_name_when_title_blank(client):
    assert _submit(client, "", ["起诉状.docx"]) == "起诉状"


def test_submit_marks_multi_file_task(client):
    """多文件：标题文本仍是第一个附件名，份数靠徽标显示（见列表页测试）。"""
    from app import database, models

    _submit(client, "", ["起诉状.docx", "证据一.docx", "证据二.docx"])
    session = database.get_session()
    try:
        task = session.query(models.Task).order_by(models.Task.id.desc()).first()
        names = [a.filename for a in task.attachments]
        assert count_badge(task.title, names) == "3 份"
    finally:
        session.close()


def test_submit_shortens_long_name(client):
    """端到端确认：超长自动名落库时已收成「前 20 字…」。"""
    title = _submit(client, "", ["某项目二号楼土建工程施工合同补充协议附件一.docx", "证据一.docx"])
    assert title == "某项目二号楼土建工程施工合同补充协议附件" + ELLIPSIS


def test_submit_keeps_user_title(client):
    assert _submit(client, "某公司买卖合同纠纷", ["起诉状.docx"]) == "某公司买卖合同纠纷"


def test_submit_title_not_overwritten_by_redundant_commit(client):
    """回归：旧实现先写「（未命名任务）」再改成编号，空标题任务永远拿不到附件名。"""
    assert _submit(client, "", ["借款合同.docx"]) == "借款合同"


def test_submit_title_capped_at_column_limit(client):
    """超长文件名不得把 200 字的 title 列撑爆，且自动名收成「前 20 字…」。"""
    long_name = "长" * 300 + ".docx"
    title = _submit(client, "", [long_name])
    assert len(title) <= TITLE_MAX
    assert title == "长" * AUTO_BASE_MAX + ELLIPSIS


# --------------------------------------------------------------------------- #
# 列表页：份数确实渲染成徽标，且不再拼进标题文本
# --------------------------------------------------------------------------- #
def test_results_page_renders_count_badge(client):
    _submit(client, "", ["起诉状.docx", "证据一.docx", "证据二.docx"])
    html = client.get("/results").text
    assert 'class="badge badge-count"' in html
    assert "3 份" in html
    # 旧做法「等3份」拼在标题尾部，必须已消失
    assert "等3份" not in html


def test_results_page_no_badge_for_single_file(client):
    _submit(client, "", ["借款合同.docx"])
    html = client.get("/results").text
    assert "badge-count" not in html


def test_results_page_no_badge_for_user_title(client):
    """手填案号不挂份数徽标。"""
    _submit(client, "（2024）津0112民初1号", ["a.docx", "b.docx"])
    html = client.get("/results").text
    assert "（2024）津0112民初1号" in html
    assert "badge-count" not in html
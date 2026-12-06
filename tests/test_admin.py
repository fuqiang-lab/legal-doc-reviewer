"""后台配置测试（验收 A7）与导出测试（验收 A8）。

A7 判定：后台改提示词后，新任务发给假 LLM 的**请求体**包含新关键字。
A8 判定：ZIP 含 tasks.json + 报告 md + 附件原件，可正常解压。
"""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest

from app import auth, database, models

pytest.importorskip("httpx", reason="TestClient 需要 httpx")


@pytest.fixture()
def client(monkeypatch):
    from starlette.testclient import TestClient

    from app.main import create_app
    from app.services import queue_worker

    database.reset_engine()
    database.init_db()

    monkeypatch.setattr(
        queue_worker.QueueWorker,
        "__init__",
        _patched_worker_init(queue_worker),
    )
    monkeypatch.setattr(queue_worker, "_worker", None, raising=False)

    app = create_app()
    with TestClient(app) as c:
        yield c
    queue_worker.stop_worker()
    database.reset_engine()


def _patched_worker_init(queue_worker):
    original = queue_worker.QueueWorker.__init__

    def patched(self, *args, **kwargs):
        kwargs["run_fn"] = lambda tid, sf: queue_worker.TaskRunOutcome(ok=True, note="假成功")
        kwargs.setdefault("max_workers", 1)
        original(self, *args, **kwargs)

    return patched


def csrf(client) -> str:
    client.get("/")
    return client.cookies.get("ldr_csrf", "")


def login(client) -> None:
    token = csrf(client)
    resp = client.post(
        "/admin/login",
        data={"password": auth.admin_password(), "csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text


# --------------------------------------------------------------------------- #
# 认证
# --------------------------------------------------------------------------- #
def test_admin_requires_login(client):
    resp = client.get("/admin", follow_redirects=False)
    assert resp.status_code == 303
    assert "/admin/login" in resp.headers["location"]


def test_admin_rejects_wrong_password(client):
    token = csrf(client)
    resp = client.post(
        "/admin/login", data={"password": "definitely-wrong", "csrf_token": token}
    )
    assert resp.status_code == 401
    assert "口令不正确" in resp.text


def test_admin_login_success_and_pages(client):
    login(client)
    for path in ("/admin", "/admin/models", "/admin/prompts", "/admin/redaction"):
        resp = client.get(path)
        assert resp.status_code == 200, path
    assert "全局运行参数" in client.get("/admin").text
    assert "模型配置" in client.get("/admin/models").text
    assert "待核实" in client.get("/admin/prompts").text
    assert "拼音首字母" in client.get("/admin/redaction").text


def test_admin_password_is_random_not_hardcoded(client):
    pwd = auth.admin_password()
    assert len(pwd) >= 16
    assert pwd not in ("admin", "123456", "password")
    assert (Path(__import__("app.settings", fromlist=["x"]).data_dir()) / ".admin_password").exists()


# --------------------------------------------------------------------------- #
# 多模型配置（需求 1）
# --------------------------------------------------------------------------- #
def _create_model(client, *, name, model, api_key="", model_type="text", set_active=False,
                  runtime=None):
    """通过后台表单新增模型，返回新模型 id。``runtime=None`` 表示**不提交**该字段。"""
    token = csrf(client)
    data = {
        "csrf_token": token,
        "name": name,
        "api_url": "http://10.0.0.9:8000/v1",
        "api_key": api_key,
        "model": model,
        "model_type": model_type,
        "context_window": "64000",
        "max_tokens": "4096",
        "temperature": "0.3",
        "req_timeout": "120",
    }
    if runtime is not None:
        data["runtime"] = runtime
    resp = client.post(
        "/admin/models/create",
        data=data,
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    session = database.get_session()
    try:
        row = session.query(models.ModelConfig).filter_by(name=name).one()
        mid = row.id
    finally:
        session.close()
    if set_active:
        client.post(
            f"/admin/models/{mid}/activate",
            data={"csrf_token": csrf(client)},
            follow_redirects=False,
        )
    return mid


def test_create_model_encrypts_key_and_first_becomes_active(client):
    from app import crypto

    login(client)
    mid = _create_model(client, name="本地模型", model="m-1", api_key="sk-live-secret-0001",
                        model_type="multimodal")

    session = database.get_session()
    try:
        row = session.get(models.ModelConfig, mid)
        assert row.api_url == "http://10.0.0.9:8000/v1"
        assert row.model == "m-1"
        assert row.model_type == models.MODEL_TYPE_MULTIMODAL
        assert row.context_window == 64000 and row.max_tokens == 4096
        assert row.req_timeout == 120
        assert row.api_key_encrypted.startswith(crypto.ENTER_PREFIX)
        assert "sk-live-secret-0001" not in row.api_key_encrypted, "API Key 必须加密存储"
        assert crypto.decrypt(row.api_key_encrypted) == "sk-live-secret-0001"
        assert row.is_active is True, "第一个模型应自动激活"
    finally:
        session.close()

    page = client.get("/admin/models").text
    assert "sk-live-secret-0001" not in page, "页面不得回显明文 Key"


# --------------------------------------------------------------------------- #
# 运行位置（本地 / 云端）：决定送进模型的是原文还是脱敏文本
# --------------------------------------------------------------------------- #
def test_new_model_defaults_to_cloud_when_field_absent(client):
    """表单没提交 runtime 时必须落到 cloud（fail-safe），否则原文会外传给云端。"""
    login(client)
    mid = _create_model(client, name="没填运行位置", model="m-x")

    session = database.get_session()
    try:
        row = session.get(models.ModelConfig, mid)
        assert (row.runtime or models.MODEL_RUNTIME_CLOUD) == models.MODEL_RUNTIME_CLOUD
    finally:
        session.close()


def test_create_model_with_local_runtime(client):
    login(client)
    mid = _create_model(client, name="内网模型", model="m-local", runtime="local")

    session = database.get_session()
    try:
        assert session.get(models.ModelConfig, mid).runtime == models.MODEL_RUNTIME_LOCAL
    finally:
        session.close()


def test_illegal_runtime_falls_back_to_cloud(client):
    """写成 'remote'/'aws' 之类的值一律按云端处理，不允许"拼错就外传原文"。"""
    login(client)
    mid = _create_model(client, name="拼错的", model="m-bad", runtime="something-else")
    session = database.get_session()
    try:
        assert session.get(models.ModelConfig, mid).runtime == models.MODEL_RUNTIME_CLOUD
    finally:
        session.close()


def test_update_model_changes_runtime(client):
    login(client)
    mid = _create_model(client, name="待切换", model="m-switch", runtime="cloud")

    session = database.get_session()
    try:
        row = session.get(models.ModelConfig, mid)
        row.is_active = False  # 非激活模型更容易在列表里找到，此处直接走 update 接口
        session.commit()
    finally:
        session.close()

    token = csrf(client)
    client.post(
        f"/admin/models/{mid}/update",
        data={
            "csrf_token": token,
            "name": "待切换",
            "api_url": "http://10.0.0.9:8000/v1",
            "model": "m-switch",
            "model_type": "text",
            "runtime": "local",
            "context_window": "64000",
            "max_tokens": "4096",
            "temperature": "0.3",
            "req_timeout": "120",
        },
        follow_redirects=False,
    )
    session = database.get_session()
    try:
        assert session.get(models.ModelConfig, mid).runtime == models.MODEL_RUNTIME_LOCAL
    finally:
        session.close()


def test_create_model_tolerates_missing_runtime_attribute(client):
    """回归：脚本/旧调用方传进来的表单对象可能没有 runtime 字段，不能因此崩掉。"""
    from app.services import model_store

    form = type(
        "F",
        (),
        {
            "name": "旧调用方",
            "api_url": "http://x/v1",
            "model": "m",
            "model_type": models.MODEL_TYPE_TEXT,
            "context_window": 8000,
            "max_tokens": 1024,
            "temperature": 0.2,
            "req_timeout": 60,
        },
    )()
    session = database.get_session()
    try:
        row = model_store.create_model(session, form)
        assert row.runtime == models.MODEL_RUNTIME_CLOUD
    finally:
        session.close()


def test_only_one_model_active_at_a_time(client):
    login(client)
    first = _create_model(client, name="模型A", model="a")
    second = _create_model(client, name="模型B", model="b")

    # 激活 B
    client.post(f"/admin/models/{second}/activate", data={"csrf_token": csrf(client)},
                follow_redirects=False)

    session = database.get_session()
    try:
        actives = [m.name for m in session.query(models.ModelConfig).filter_by(is_active=True).all()]
        assert actives == ["模型B"], "同一时刻只能有一个激活模型"
        assert session.get(models.ModelConfig, first).is_active is False
    finally:
        session.close()

    # 再切回 A
    client.post(f"/admin/models/{first}/activate", data={"csrf_token": csrf(client)},
                follow_redirects=False)
    session = database.get_session()
    try:
        actives = [m.name for m in session.query(models.ModelConfig).filter_by(is_active=True).all()]
        assert actives == ["模型A"]
    finally:
        session.close()


def test_active_model_is_used_by_new_tasks(client):
    """激活哪个模型，新任务的请求就用哪个 model 名。"""
    from app.services.llm_client import LLMCallResult
    from app.services.pipeline import run_pipeline

    login(client)
    _create_model(client, name="模型A", model="model-a", set_active=True)
    b = _create_model(client, name="模型B", model="model-b", set_active=True)

    import docx

    tmp = Path(__import__("tempfile").mkdtemp())
    path = tmp / "材料.docx"
    doc = docx.Document()
    doc.add_paragraph("案件材料。")
    doc.save(str(path))

    session = database.get_session()
    task = models.Task(title="激活测试", status=models.TASK_PENDING)
    session.add(task)
    session.commit()
    session.add(models.Attachment(task_id=task.id, filename="材料.docx",
                                  stored_path=str(path), size=1))
    session.commit()
    tid = task.id
    session.close()

    seen_models: list[str] = []

    def fake_llm(messages, *, model, temperature, max_tokens, timeout):
        seen_models.append(model)
        return LLMCallResult(ok=True, content='{"summary":"ok"}', raw="{}", model=model)

    result = run_pipeline(tid, database.get_session, call_llm_fn=fake_llm)
    assert result.ok, result.error
    assert set(seen_models) == {"model-b"}, f"应只用激活模型的名称，实际：{seen_models}"

    session = database.get_session()
    task = session.get(models.Task, tid)
    assert task.llm_model == "model-b"
    session.close()


def test_cannot_delete_active_model(client):
    login(client)
    mid = _create_model(client, name="唯一模型", model="solo")

    resp = client.post(f"/admin/models/{mid}/delete", data={"csrf_token": csrf(client)},
                       follow_redirects=False)
    assert resp.status_code == 303
    page = client.get("/admin/models").text
    assert "不能删除当前激活的模型" in page

    session = database.get_session()
    assert session.get(models.ModelConfig, mid) is not None, "激活模型不应被删除"
    session.close()


def test_delete_inactive_model_succeeds(client):
    login(client)
    _create_model(client, name="保留的", model="keep", set_active=True)
    victim = _create_model(client, name="要删的", model="bye")

    client.post(f"/admin/models/{victim}/delete", data={"csrf_token": csrf(client)},
                follow_redirects=False)

    session = database.get_session()
    assert session.get(models.ModelConfig, victim) is None
    assert session.query(models.ModelConfig).count() == 1
    session.close()


def test_edit_blank_key_keeps_existing(client):
    from app import crypto

    login(client)
    mid = _create_model(client, name="改我", model="m", api_key="sk-keep-me")

    client.post(
        f"/admin/models/{mid}/update",
        data={
            "csrf_token": csrf(client),
            "name": "改我",
            "api_url": "http://y/v1",
            "api_key": "",
            "model": "m2",
            "model_type": "text",
            "context_window": "32000",
            "max_tokens": "1024",
            "temperature": "0.2",
            "req_timeout": "60",
        },
        follow_redirects=False,
    )

    session = database.get_session()
    row = session.get(models.ModelConfig, mid)
    assert row.api_url == "http://y/v1"
    assert row.model == "m2"
    assert crypto.decrypt(row.api_key_encrypted) == "sk-keep-me", "留空不应清空已存 Key"
    session.close()


def test_no_model_configured_fails_task_with_readable_error(client):
    """一个模型都没有时，任务必须以可读原因失败，而不是静默卡住。"""
    from app.services.pipeline import run_pipeline

    session = database.get_session()
    for row in session.query(models.ModelConfig).all():
        session.delete(row)
    session.commit()
    task = models.Task(title="无模型", status=models.TASK_PENDING)
    session.add(task)
    session.commit()
    tid = task.id
    session.close()

    result = run_pipeline(tid, database.get_session, call_llm_fn=lambda *a, **k: None)
    assert result.ok is False
    assert "尚未配置任何大模型" in result.error


# --------------------------------------------------------------------------- #
# 全局运行参数
# --------------------------------------------------------------------------- #
def test_settings_save_persists_runtime_flags(client):
    login(client)
    token = csrf(client)
    resp = client.post(
        "/admin",
        data={"max_workers": "3", "redact_enabled": "on", "csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    session = database.get_session()
    cfg = session.get(models.LLMSettings, 1)
    assert cfg.max_workers == 3
    assert cfg.redact_enabled is True
    session.close()


def test_settings_save_rejects_invalid_law_dir(client, tmp_path):
    """法规库路径不合法时拒绝保存，且不能把坏路径写进数据库。"""
    login(client)
    token = csrf(client)
    bad = tmp_path / "不是法规库"
    bad.mkdir()

    resp = client.post(
        "/admin",
        data={"max_workers": "2", "law_md_dir": str(bad), "csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    session = database.get_session()
    cfg = session.get(models.LLMSettings, 1)
    assert (cfg.law_md_dir or "") == ""
    session.close()


def test_settings_save_accepts_valid_law_dir(client, tmp_path):
    """合法法规库路径应被保存，并能被 pipeline 读到。"""
    login(client)
    lib = tmp_path / "lawdb"
    (lib / "民法商法").mkdir(parents=True)
    (lib / "民法商法" / "中华人民共和国民法典.md").write_text(
        "# 中华人民共和国民法典\n\n### 第五百七十七条\n当事人一方不履行合同义务的，应当承担违约责任。\n",
        encoding="utf-8",
    )
    (lib / "_index.json").write_text(
        json.dumps(
            {
                "files": {
                    "民法商法/中华人民共和国民法典.docx": {
                        "ok": True,
                        "title": "中华人民共和国民法典",
                        "category": "民法商法",
                        "articles": 1,
                        "md": "民法商法/中华人民共和国民法典.md",
                        "source_file": "民法商法/中华人民共和国民法典.docx",
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    token = csrf(client)
    resp = client.post(
        "/admin",
        data={"max_workers": "2", "law_md_dir": str(lib), "csrf_token": token},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    session = database.get_session()
    cfg = session.get(models.LLMSettings, 1)
    assert cfg.law_md_dir == str(lib)
    session.close()


def _make_lib(root: Path, n_articles: int = 1) -> Path:
    """造一个最小可用的法规库目录（_index.json + 一份 md）。"""
    root.mkdir(parents=True, exist_ok=True)
    (root / "民法典.md").write_text("# 中华人民共和国民法典\n", encoding="utf-8")
    (root / "_index.json").write_text(
        json.dumps(
            {
                "files": {
                    "民法典.md": {
                        "ok": True,
                        "title": "中华人民共和国民法典",
                        "category": "民法商法",
                        "articles": n_articles,
                        "md": "民法典.md",
                        "source_file": "民法典.md",
                    }
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    return root


def test_save_with_blank_form_and_env_law_dir_says_configured(client, tmp_path, monkeypatch):
    """环境变量已指定法规库、表单留空时，提示语不能说「未配置法规库」。

    这是用户实际踩到的坑：上方绿字说「未配置法规库，引用将标注待核实」，
    下方 status 区却显示「当前法规库可用：19435 部法」，自相矛盾。
    """
    lib = _make_lib(tmp_path / "lawdb", n_articles=42)
    monkeypatch.setenv("LDR_LAW_MD_DIR", str(lib))

    login(client)
    token = csrf(client)
    resp = client.post(
        "/admin",
        data={"max_workers": "2", "law_md_dir": "", "csrf_token": token},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    body = resp.text
    # 提示语必须承认法规库已被环境变量指定
    assert "未配置法规库" not in body
    assert "LDR_LAW_MD_DIR" in body
    assert "1 部法、42 条条文" in body


def test_save_with_env_law_dir_unavailable_reports_error(client, tmp_path, monkeypatch):
    """环境变量指向坏目录时，提示语要明说不可用，不能假装配置成功。"""
    monkeypatch.setenv("LDR_LAW_MD_DIR", str(tmp_path / "不存在"))

    login(client)
    token = csrf(client)
    resp = client.post(
        "/admin",
        data={"max_workers": "2", "law_md_dir": "", "csrf_token": token},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert "不可用" in resp.text


def test_save_with_both_env_and_db_dir_prefers_db_dir(client, tmp_path, monkeypatch):
    """环境变量与后台配置都有时，**以后台配置为准**，环境变量降为兜底。

    反过来的顺序（环境变量优先）会让本页的目录选择器形同只读：
    选了、存了，分析时却不生效。
    """
    env_lib = _make_lib(tmp_path / "envlib", n_articles=3)
    db_lib = _make_lib(tmp_path / "dblib", n_articles=7)
    monkeypatch.setenv("LDR_LAW_MD_DIR", str(env_lib))

    login(client)
    token = csrf(client)
    resp = client.post(
        "/admin",
        data={"max_workers": "2", "law_md_dir": str(db_lib), "csrf_token": token},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    body = resp.text
    assert "按本页配置" in body, "提示语必须说明本页配置生效"
    assert "7 条条文" in body, "状态区显示的应是本页配置的那个库"
    assert "兜底" in body, "环境变量仍要说明它的兜底角色"
    # 表单值存库
    session = database.get_session()
    cfg = session.get(models.LLMSettings, 1)
    assert cfg.law_md_dir == str(db_lib)
    session.close()


def test_law_dirs_requires_login(client):
    """目录浏览接口暴露服务端文件结构，未登录必须拒绝。"""
    resp = client.get("/admin/law-dirs", params={"path": "/"}, follow_redirects=False)
    assert resp.status_code == 303
    assert "/admin/login" in resp.headers["location"]


def test_law_dirs_lists_subdirs_and_flags_libraries(client, tmp_path, monkeypatch):
    """浏览接口列出子目录，并标出哪些是法规库。"""
    base = tmp_path / "browse"
    base.mkdir()
    _make_lib(base / "lawdb", n_articles=5)
    (base / "普通目录").mkdir()
    (base / ".隐藏目录").mkdir()

    login(client)
    resp = client.get("/admin/law-dirs", params={"path": str(base)})
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    names = [e["name"] for e in data["entries"]]
    assert "lawdb" in names
    assert "普通目录" in names
    assert ".隐藏目录" not in names, "隐藏目录不应出现在选择器里"
    # 法规库排前面
    assert names[0] == "lawdb"

    lib_entry = next(e for e in data["entries"] if e["name"] == "lawdb")
    assert lib_entry["is_library"] is True
    # 标签报告的是「几部法」，不是条文数
    assert "1 部" in lib_entry["label"]
    plain = next(e for e in data["entries"] if e["name"] == "普通目录")
    assert plain["is_library"] is False


def test_law_dirs_handles_missing_dir(client, tmp_path):
    """不存在的目录返回 ok=False + 中文错误，而不是 500。"""
    login(client)
    resp = client.get("/admin/law-dirs", params={"path": str(tmp_path / "nope")})
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is False
    assert "目录不存在" in data["error"]


def test_law_dirs_normalizes_traversal(client, tmp_path, monkeypatch):
    """带 .. 的路径被归一化成绝对路径，不会越权到合法范围之外。"""
    base = tmp_path / "browse2"
    base.mkdir()
    (base / "child").mkdir()
    login(client)

    resp = client.get("/admin/law-dirs", params={"path": str(base / "child" / "..")})
    data = resp.json()
    assert data["ok"] is True
    # resolve() 之后应回到 base 本身，而不是字面上带着 child/..
    assert Path(data["path"]).resolve() == base.resolve()


def test_law_dirs_defaults_to_env_law_dir(client, tmp_path, monkeypatch):
    """不传 path 时默认落在当前生效的法规库上，省去用户逐级点。"""
    lib = _make_lib(tmp_path / "envlib")
    monkeypatch.setenv("LDR_LAW_MD_DIR", str(lib))
    login(client)

    data = client.get("/admin/law-dirs").json()
    assert data["ok"] is True
    assert Path(data["path"]).resolve() == lib.resolve()


def test_settings_page_renders_picker_controls(client):
    """页面要有选择器控件，且输入框仍提交 law_md_dir（手填兜底）。"""
    login(client)
    html = client.get("/admin").text
    assert 'id="law-dir-input"' in html
    assert 'name="law_md_dir"' in html
    assert 'id="law-browse-btn"' in html
    assert "/admin/law-dirs" in html


# --------------------------------------------------------------------------- #
# A7：改提示词 → 新任务请求体含新关键字
# --------------------------------------------------------------------------- #
def test_a7_edited_prompt_reaches_llm_request(client, tmp_path):
    from app.services.llm_client import LLMCallResult
    from app.services.pipeline import run_pipeline

    login(client)
    # 需要有一个激活模型，否则 pipeline 会以"未配置模型"提前失败
    _create_model(client, name="A7 模型", model="fake-model")
    token = csrf(client)
    marker = "自定义关键字-ZXQ7788"
    new_prompt = (
        "任务：案情梳理。请在摘要中体现：" + marker + "\n"
        "严格使用如下 JSON 结构（只输出 JSON）：\n"
        '{"summary": "摘要", "disputes": [], "timeline": [], "key_facts": [], "parties": [], '
        '"amounts": [], "missing_info": []}'
    )
    resp = client.post(
        "/admin/prompts",
        data={
            "csrf_token": token,
            "content_summarize": new_prompt,
            "enabled_summarize": "on",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303

    # 断言：后台确实保存了
    session = database.get_session()
    tpl = session.query(models.PromptTemplate).filter_by(key="summarize").one()
    assert marker in tpl.content
    session.close()

    # 用真实 pipeline + 假 LLM 跑一个新任务，检查请求体
    import docx

    path = tmp_path / "材料.docx"
    document = docx.Document()
    document.add_paragraph("案件材料正文。")
    document.save(str(path))

    session = database.get_session()
    task = models.Task(title="A7 测试", status=models.TASK_PENDING)
    session.add(task)
    session.commit()
    session.add(
        models.Attachment(task_id=task.id, filename="材料.docx", stored_path=str(path), size=1)
    )
    session.commit()
    task_id = task.id
    session.close()

    seen: list[list] = []

    def fake_llm(messages, *, model, temperature, max_tokens, timeout):
        seen.append(messages)
        return LLMCallResult(ok=True, content='{"summary": "ok"}', raw="{}", model=model)

    result = run_pipeline(task_id, database.get_session, call_llm_fn=fake_llm)
    assert result.ok, result.error
    assert seen, "应至少调用一次模型"
    system_prompts = [m[0]["content"] for m in seen]
    assert any(marker in s for s in system_prompts), "新任务的请求体必须包含修改后的提示词关键字"


def test_prompt_disable_takes_effect(client, tmp_path):
    from app.services.llm_client import LLMCallResult
    from app.services.pipeline import run_pipeline

    login(client)
    _create_model(client, name="禁用测试模型", model="fake-model")
    resp = client.post(
        "/admin/prompts",
        data={
            "csrf_token": csrf(client),
            "content_strategy": "第三阶段：应诉思路。只输出 JSON：{}",
            # 不勾选 enabled_strategy → 禁用
        },
        follow_redirects=False,
    )
    assert resp.status_code == 303

    session = database.get_session()
    tpl = session.query(models.PromptTemplate).filter_by(key="strategy").one()
    assert tpl.enabled is False
    session.close()

    import docx

    path = tmp_path / "m.docx"
    d = docx.Document()
    d.add_paragraph("正文")
    d.save(str(path))
    session = database.get_session()
    task = models.Task(title="禁用测试", status=models.TASK_PENDING)
    session.add(task)
    session.commit()
    session.add(models.Attachment(task_id=task.id, filename="m.docx", stored_path=str(path), size=1))
    session.commit()
    tid = task.id
    session.close()

    def fake_llm(messages, *, model, temperature, max_tokens, timeout):
        return LLMCallResult(ok=True, content="{}", raw="{}", model=model)

    result = run_pipeline(tid, database.get_session, call_llm_fn=fake_llm)
    strategy = next(s for s in result.stages if s.stage == "strategy")
    assert strategy.ok is False
    assert "禁用" in strategy.markdown


# --------------------------------------------------------------------------- #
# 脱敏规则后台编辑
# --------------------------------------------------------------------------- #
def test_redaction_rules_page_shows_parsed_rules(client):
    login(client)
    body = client.get("/admin/redaction").text
    assert "身份证" in body
    assert "当前生效的规则" in body
    assert "restit" not in body


def test_redaction_rule_edit_takes_effect_in_new_tasks(client, tmp_path):
    from app.services import redact_rules
    from app.services.redact_rules import load_rules_document

    login(client)
    token = csrf(client)
    document = load_rules_document()

    added = document + "\n" + "\n".join([
        "## 案号 | 案号 | 15",
        "```regex",
        r"[（(]\d{4}[）)]京\d{4}民初\d+号",
        "```",
        "识别民事案号。",
        "",
    ])
    resp = client.post(
        "/admin/redaction",
        data={"csrf_token": token, "action": "save", "document": added},
        follow_redirects=False,
    )
    assert resp.status_code == 303

    parsed = redact_rules.load_rules()
    assert any(r.kind == "案号" for r in parsed.rules), "保存后应立即生效"
    assert not [e for e in parsed.errors if "案号" in e], f"新规则不应报错：{parsed.errors}"

    from app.services import redact as redact_mod

    result = redact_mod.redact("本案（2023）京0105民初12345号。")
    assert "[案号#1]" in result.text


def test_redaction_save_rejects_empty_document(client):
    login(client)
    before = __import__(
        "app.services.redact_rules", fromlist=["load_rules"]
    ).load_rules()
    resp = client.post(
        "/admin/redaction",
        data={"csrf_token": csrf(client), "action": "save", "document": "# 空\n\n没有规则。"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    after = __import__(
        "app.services.redact_rules", fromlist=["load_rules"]
    ).load_rules()
    assert len(after.rules) == len(before.rules), "拒绝保存时不得破坏现有规则"


def test_redaction_preview_endpoint(client):
    login(client)
    rule_doc = "\n".join([
        "## 手机号 | 手机号 | 10",
        "```regex",
        r"(?<!\d)1[3-9]\d{9}(?!\d)",
        "```",
        "",
    ])
    resp = client.post(
        "/admin/redaction/preview",
        data={"document": rule_doc, "sample": "联系电话 13812345678"},
    )
    assert resp.status_code == 200
    assert "[手机号#1]" in resp.text
    assert "13812345678" in resp.text  # 样本文本框里仍会显示原文（输入框回填）
    assert "预览结果（命中 1 处）" in resp.text


# --------------------------------------------------------------------------- #
# A8：导出
# --------------------------------------------------------------------------- #
def _seed_task_with_files(tmp_path: Path) -> int:
    session = database.get_session()
    task = models.Task(title="导出测试案件", status=models.TASK_DONE, redaction_count=2)
    session.add(task)
    session.commit()

    att_file = tmp_path / "起诉状.docx"
    att_file.write_bytes(b"fake-docx-bytes")
    session.add(
        models.Attachment(
            task_id=task.id,
            filename="起诉状.docx",
            stored_path=str(att_file),
            size=att_file.stat().st_size,
            mime="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            extract_status=models.EXTRACT_OK,
            char_count=88,
        )
    )
    for stage in models.STAGES:
        session.add(
            models.Report(task_id=task.id, stage=stage, markdown=f"# {stage} 报告内容", raw_json="{}")
        )
    session.add(
        models.RedactionRecord(
            task_id=task.id, kind="身份证", placeholder="[身份证#1]", origin_snippet="110101199003078234"
        )
    )
    session.commit()
    tid = task.id
    session.close()
    return tid


def test_a8_export_zip_contains_json_reports_and_attachments(client, tmp_path):
    tid = _seed_task_with_files(tmp_path)
    resp = client.get(f"/export/task/{tid}")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"

    buffer = io.BytesIO(resp.content)
    with zipfile.ZipFile(buffer) as zf:
        names = zf.namelist()
        assert "tasks.json" in names
        assert any(n.startswith("reports/") and n.endswith(".md") for n in names)
        assert any(n.startswith("attachments/") for n in names)
        assert zf.testzip() is None, "ZIP 应可正常解压校验"

        manifest = json.loads(zf.read("tasks.json").decode("utf-8"))
        assert manifest["task_count"] == 1
        task_json = manifest["tasks"][0]
        assert task_json["id"] == tid
        assert task_json["title"] == "导出测试案件"
        assert task_json["attachments"][0]["filename"] == "起诉状.docx"
        assert task_json["redactions"][0]["placeholder"] == "[身份证#1]"
        assert len(task_json["reports"]) == 3

        md_names = [n for n in names if n.startswith("reports/") and n.endswith(".md")]
        assert len(md_names) == 3, f"三阶段报告都应导出：{md_names}"
        # 三阶段合并的 Word 也随包给出（与脱敏附件包口径一致）
        docx_names = [n for n in names if n.startswith("reports/") and n.endswith("_分析报告.docx")]
        assert len(docx_names) == 1, f"应有一份合并 Word：{names}"
        assert not any(n.endswith(".ERROR.txt") for n in names)
        attachment_names = [n for n in names if n.startswith("attachments/")]
        assert any(n.endswith("起诉状.docx") for n in attachment_names)
        assert zf.read(attachment_names[0]) == b"fake-docx-bytes"


def test_a8_export_all_zip(client, tmp_path):
    _seed_task_with_files(tmp_path)
    resp = client.get("/export/zip")
    assert resp.status_code == 200
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        manifest = json.loads(zf.read("tasks.json"))
    assert manifest["task_count"] >= 1


def test_export_missing_original_is_marked_not_silently_dropped(client):
    session = database.get_session()
    task = models.Task(title="缺原件", status=models.TASK_DONE)
    session.add(task)
    session.commit()
    session.add(
        models.Attachment(
            task_id=task.id,
            filename="丢失.pdf",
            stored_path="/nonexistent/path/x.pdf",
            size=10,
            extract_status=models.EXTRACT_OK,
        )
    )
    session.commit()
    tid = task.id
    session.close()

    resp = client.get(f"/export/task/{tid}")
    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        names = zf.namelist()
    assert any(n.endswith(".MISSING.txt") for n in names), "原件缺失必须留痕，不能静默跳过"


def test_single_report_download(client, tmp_path):
    tid = _seed_task_with_files(tmp_path)
    resp = client.get(f"/export/task/{tid}/summarize.md")
    assert resp.status_code == 200
    assert "text/markdown" in resp.headers["content-type"]
    assert "summarize 报告内容" in resp.text
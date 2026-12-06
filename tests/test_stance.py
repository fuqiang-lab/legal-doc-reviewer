"""分析立场（提交页选项）的测试：归一化、提示词注入、双方视角渲染、页面与导出透传。

需求：提交页可选「代表甲方 / 代表乙方 / 双方立场分别分析」，后续案情分析、法规整理、
应诉思路都以所选立场为准。这里分三层验证：

1. 纯函数层（``app/services/stance.py``）：归一化与渲染，不碰 DB；
2. pipeline 层：不同立场确实改变了发给模型的 system 提示词与最终报告的写法；
3. Web 层：提交页有选项、提交值落库、非法值有兜底，页面与导出都标出立场。
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from pathlib import Path
from typing import Any

import pytest

from app import database, models
from app.services import pipeline as pipeline_mod
from app.services import stance as stance_mod
from app.services.llm_client import LLMCallResult

pytest.importorskip("httpx", reason="TestClient 需要 httpx")


# --------------------------------------------------------------------------- #
# 假 LLM（与 test_pipeline 同口径：记录 system 提示词，按阶段返回 JSON）
# --------------------------------------------------------------------------- #
class FakeLLM:
    def __init__(self, responses: dict[str, Any] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.responses = responses or {}

    def __call__(self, messages, *, model, temperature, max_tokens, timeout) -> LLMCallResult:
        system = messages[0]["content"]
        if isinstance(system, list):
            system = "".join(p.get("text", "") for p in system if isinstance(p, dict))
        user = messages[-1]["content"]
        if isinstance(user, list):
            user = "".join(p.get("text", "") for p in user if isinstance(p, dict))
        keys = {"summarize": "请阅读以下材料", "legal_basis": "法律规范", "strategy": "应诉思路"}
        stage = min(
            keys,
            key=lambda k: system.find(keys[k]) if system.find(keys[k]) >= 0 else 10**9,
        )
        if system.find(keys[stage]) < 0:
            stage = "summarize"
        self.calls.append({"system": system, "user": user, "stage": stage})
        payload = self.responses.get(stage, {})
        content = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        return LLMCallResult(ok=True, content=content, raw=content, model=model)

    def system_of(self, stage: str) -> str:
        return next(c["system"] for c in self.calls if c["stage"] == stage)


DEFAULT_RESPONSES: dict[str, Any] = {
    "summarize": {
        "summary": "甲方主张乙方付款。",
        "stance_note": "甲方为发包方 XXX，乙方为承包方 XXX。",
        "disputes": ["工程款是否应付"],
        "key_facts": ["合同约定验收后付款"],
    },
    "legal_basis": {
        "laws": [
            {
                "law_name": "《中华人民共和国民法典》",
                "article": "第五百七十七条",
                "content": "当事人一方不履行合同义务的，应当承担违约责任。",
                "source": "2021年1月1日施行",
                "confidence": "confirmed",
            }
        ],
        "by_party": [
            {
                "law_name": "中华人民共和国民法典",
                "article": "第五百七十七条",
                "favor": "甲方",
                "note": "乙方违约时甲方可主张违约责任",
            },
            {
                "law_name": "中华人民共和国民法典",
                "article": "第八百零一条",
                "favor": "乙方",
                "note": "甲方未按期支付进度款时乙方可停工",
            },
        ],
        "verify_note": "无",
    },
    "strategy": {
        "positions": ["要求乙方承担逾期责任"],
        "defense_arguments": [{"point": "甲方已付款", "basis": "转账记录"}],
        "evidence_directions": [{"item": "付款凭证", "purpose": "证明已付款"}],
        "risks": [{"risk": "验收单缺失", "level": "中", "mitigation": "补签验收单"}],
        "next_steps": ["补充流水"],
        "by_party": {
            "party_a": {
                "positions": ["要求乙方承担逾期违约责任"],
                "defense_arguments": [{"point": "乙方逾期交付", "basis": "《民法典》第五百七十七条"}],
                "evidence_directions": [{"item": "验收记录", "purpose": "证明逾期"}],
                "risks": [{"risk": "验收标准不明", "level": "中", "mitigation": "申请鉴定"}],
            },
            "party_b": {
                "positions": ["主张工程款应上调"],
                "defense_arguments": [{"point": "甲方未按约提供图纸", "basis": "《民法典》第八百零一条"}],
                "evidence_directions": [{"item": "往来函件", "purpose": "证明甲方原因停工"}],
                "risks": [{"risk": "停工证据不足", "level": "高", "mitigation": "补现场记录"}],
            },
        },
    },
}


# --------------------------------------------------------------------------- #
# 夹具
# --------------------------------------------------------------------------- #
@pytest.fixture()
def env(tmp_path: Path):
    database.reset_engine()
    session = database.get_session()
    database.init_db()
    pipeline_mod.ensure_default_prompts(session)
    session.add(models.LLMSettings(id=1, max_workers=1, redact_enabled=True, store_original=True))
    session.commit()
    from conftest import seed_active_model

    seed_active_model(session, model_type=models.MODEL_TYPE_TEXT, context_window=8000, max_tokens=1024)
    session.close()
    yield tmp_path
    database.reset_engine()


def make_docx(path: Path, text: str) -> Path:
    import docx

    document = docx.Document()
    for line in text.splitlines():
        document.add_paragraph(line)
    path.parent.mkdir(parents=True, exist_ok=True)
    document.save(str(path))
    return path


def create_task(stance: str | None = "party_a", *, dirty: bool = False, base: Path) -> int:
    """建一个带 1 个附件的任务。

    ``dirty=True`` 时把 harness 列写成模型不认识的值，模拟「迁移前/被手工改坏」的数据行。
    （列本身是 NOT NULL DEFAULT 'both'，真实库里不会出现 NULL——迁移已把老行补成 both。）
    """
    path = make_docx(base / "材料.docx", "甲方 XXX 与乙方 XXX 签订工程合同。")
    session = database.get_session()
    task = models.Task(title="立场测试", status=models.TASK_PENDING, stance=stance or "both")
    session.add(task)
    session.commit()
    session.add(models.Attachment(task_id=task.id, filename="合同.docx", stored_path=str(path), size=1))
    session.commit()
    tid = task.id
    if dirty:
        from sqlalchemy import text as sql_text

        session.execute(sql_text("UPDATE task SET stance = '不像话的立场' WHERE id = :i"), {"i": tid})
        session.commit()
    session.close()
    return tid


# --------------------------------------------------------------------------- #
# 1) 纯函数层
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    "raw,expected",
    [
        ("party_a", stance_mod.STANCE_PARTY_A),
        ("party_b", stance_mod.STANCE_PARTY_B),
        ("both", stance_mod.STANCE_BOTH),
        ("甲方", stance_mod.STANCE_PARTY_A),
        ("代表乙方", stance_mod.STANCE_PARTY_B),
        ("", stance_mod.STANCE_BOTH),
        (None, stance_mod.STANCE_BOTH),
        ("PARTY_A", stance_mod.STANCE_PARTY_A),
        ("  party_b  ", stance_mod.STANCE_PARTY_B),
        ("瞎写", stance_mod.STANCE_BOTH),
    ],
)
def test_normalize_stance(raw, expected):
    assert stance_mod.normalize_stance(raw) == expected


def test_stance_labels_cover_all_options():
    assert set(stance_mod.STANCE_LABELS) == set(stance_mod.STANCES)
    for value in stance_mod.STANCES:
        assert stance_mod.STANCE_LABELS[value]


def test_prompt_block_names_the_party_and_forbids_flipping_facts():
    a = stance_mod.prompt_block("party_a")
    b = stance_mod.prompt_block("party_b")
    assert "代表甲方" in a and "代表乙方" in b
    assert "代表乙方" not in a, "代表甲方的提示词里不能出现代表乙方"
    # 立场不同但都必须保留「事实不可改写」的约束
    for text in (a, b):
        assert "不得因为立场而对事实作相反陈述" in text
        assert "甲方" in text and "乙方" in text


def test_both_strategy_block_asks_for_two_sets():
    block = stance_mod.strategy_prompt_block("both")
    assert "双方立场分别分析" in block
    assert "party_a" not in block  # 提示词里不出现内部字段名
    assert "甲方立场" in block and "乙方立场" in block


def test_render_strategy_parties_lists_both_sides():
    text = stance_mod.render_strategy_parties(DEFAULT_RESPONSES["strategy"])
    assert "### 甲方立场" in text and "### 乙方立场" in text
    assert "要求乙方承担逾期违约责任" in text
    assert "主张工程款应上调" in text
    # 甲方与乙方两个小节必须分开出现，甲方在前
    assert text.index("### 甲方立场") < text.index("### 乙方立场")


def test_render_strategy_parties_empty_when_model_ignores_structure():
    assert stance_mod.render_strategy_parties({"positions": ["x"]}) == ""
    assert stance_mod.render_strategy_parties(None) == ""
    # 只有一侧有内容时，空的那一侧不渲染空标题
    only_a = {"by_party": {"party_a": {"positions": ["甲方主张"]}}}
    text = stance_mod.render_strategy_parties(only_a)
    assert "### 甲方立场" in text
    assert "### 乙方立场" not in text


def test_legal_by_party_buckets_and_unknown_favor():
    buckets = stance_mod.legal_by_party_block(DEFAULT_RESPONSES["legal_basis"])
    assert any("第五百七十七条" in x for x in buckets["甲方"])
    assert any("第八百零一条" in x for x in buckets["乙方"])
    # 认不出的 favor 不丢弃，落到「未标注」
    weird = {
        "by_party": [
            {"law_name": "某法", "article": "第一条", "favor": "也许对原告？", "note": "说不清"}
        ]
    }
    assert stance_mod.legal_by_party_block(weird)[stance_mod.FAVOR_UNKNOWN]


# --------------------------------------------------------------------------- #
# 2) pipeline 层：立场真的改变了发给模型的内容与报告写法
# --------------------------------------------------------------------------- #
def test_party_a_stance_reaches_every_stage_prompt(env):
    tid = create_task("party_a", base=env)
    fake = FakeLLM(DEFAULT_RESPONSES)
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)

    assert result.ok, result.error
    assert len(fake.calls) == 3
    for call in fake.calls:
        assert "代表甲方" in call["system"], f"{call['stage']} 阶段缺少立场说明"
        assert "代表乙方" not in call["system"], f"{call['stage']} 阶段混入了乙方立场"
    assert any("本次分析立场：代表甲方" in n for n in result.notes)


def test_party_b_stance_is_used_when_selected(env):
    tid = create_task("party_b", base=env)
    fake = FakeLLM(DEFAULT_RESPONSES)
    pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)

    for call in fake.calls:
        assert "代表乙方" in call["system"]
        assert "代表甲方" not in call["system"]


def test_both_stance_renders_both_sides_and_no_single_side_leak(env):
    tid = create_task("both", base=env)
    fake = FakeLLM(DEFAULT_RESPONSES)
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)
    assert result.ok, result.error

    strategy = next(s for s in result.stages if s.stage == "strategy").markdown
    assert "双方立场分别如下" in strategy
    assert "甲方立场" in strategy and "乙方立场" in strategy
    assert "工程款应上调" in strategy, "乙方立场的内容必须原样出现在报告里"

    legal = next(s for s in result.stages if s.stage == "legal_basis").markdown
    assert "双方立场下的依据分布" in legal
    assert "第八百零一条" in legal, "乙方视角的依据要出现"

    summary = next(s for s in result.stages if s.stage == "summarize").markdown
    assert "立场对应" in summary and "发包方" in summary


def test_party_a_report_does_not_show_opponent_view(env):
    """单方立场的报告里不能出现对方的成套思路：用户没要那个立场。"""
    tid = create_task("party_a", base=env)
    fake = FakeLLM(DEFAULT_RESPONSES)
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)

    strategy = next(s for s in result.stages if s.stage == "strategy").markdown
    assert "乙方立场" not in strategy
    assert "双方立场下的依据分布" not in next(
        s for s in result.stages if s.stage == "legal_basis"
    ).markdown


def test_both_stance_with_model_ignoring_structure_is_flagged(env):
    """模型没按双方立场输出时必须明说，不能静默当成两套思路。"""
    tid = create_task("both", base=env)
    responses = json.loads(json.dumps({k: v for k, v in DEFAULT_RESPONSES.items()}))
    responses["strategy"].pop("by_party")
    responses["legal_basis"].pop("by_party")
    fake = FakeLLM(responses)
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)

    strategy = next(s for s in result.stages if s.stage == "strategy").markdown
    assert "未返回 by_party" in strategy
    legal = next(s for s in result.stages if s.stage == "legal_basis").markdown
    assert "未按甲乙方拆分" in legal


def test_legacy_task_without_stance_falls_back_to_both(env):
    """历史任务（迁移时补成 both）在运行期必须按双方立场跑，且不能被改成别的值。"""
    tid = create_task("both", base=env)
    session = database.get_session()
    assert session.get(models.Task, tid).stance == "both"
    session.close()

    fake = FakeLLM(DEFAULT_RESPONSES)
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)
    assert result.ok, result.error
    assert "双方立场分别分析" in fake.system_of("strategy")

    session = database.get_session()
    assert session.get(models.Task, tid).stance == "both"
    session.close()


def test_dirty_stance_value_is_normalized(env):
    tid = create_task("party_a", dirty=True, base=env)
    fake = FakeLLM(DEFAULT_RESPONSES)
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)
    assert result.ok, result.error
    session = database.get_session()
    assert session.get(models.Task, tid).stance == "both", "脏值应在运行时就地收敛并落库"
    session.close()


# --------------------------------------------------------------------------- #
# 3) Web 层：提交页选项、落库、列表/详情/导出
# --------------------------------------------------------------------------- #
@pytest.fixture()
def client(monkeypatch):
    from starlette.testclient import TestClient

    from app.main import create_app
    from app.services import queue_worker

    database.reset_engine()
    database.init_db()

    def patched_init(self, *args, **kwargs):
        kwargs["run_fn"] = lambda tid, sf: queue_worker.TaskRunOutcome(ok=True, note="假成功")
        kwargs.setdefault("max_workers", 1)
        original_init(self, *args, **kwargs)

    original_init = queue_worker.QueueWorker.__init__
    monkeypatch.setattr(queue_worker.QueueWorker, "__init__", patched_init)
    monkeypatch.setattr(queue_worker, "_worker", None, raising=False)

    app = create_app()
    with TestClient(app) as c:
        from conftest import seed_active_model

        session = database.get_session()
        seed_active_model(session, model="fake-model")
        session.close()
        yield c
    queue_worker.stop_worker()
    database.reset_engine()


def csrf(client) -> str:
    client.get("/")
    return client.cookies.get("ldr_csrf", "")


def make_docx_bytes() -> bytes:
    import docx

    buf = io.BytesIO()
    doc = docx.Document()
    doc.add_paragraph("甲方 XXX 与乙方 XXX 签订合同。")
    doc.save(buf)
    return buf.getvalue()


def test_submit_page_offers_three_stance_options(client):
    html = client.get("/").text
    for value, label in stance_mod.STANCE_LABELS.items():
        assert f'value="{value}"' in html, f"缺少选项 {value}"
        assert label in html, f"缺少选项文案 {label}"
    assert 'name="stance"' in html


def test_submit_page_prechecks_party_a_only(client):
    """页面预选甲方（多数委托方是甲方，省一次点击），且只能有一个 checked。

    注意：预选只发生在页面上；服务端兜底仍是 both，
    见 test_submit_without_stance_defaults_to_both —— 表单没传值时不能悄悄按甲方分析。
    """
    html = client.get("/").text
    rows = re.findall(r'<input type="radio" name="stance" value="(\w+)"(.*?)>', html, re.S)
    assert len(rows) == 3, f"应渲染 3 个立场单选项，实际 {len(rows)}"
    assert [v for v, attrs in rows if "checked" in attrs] == ["party_a"]


def test_submit_page_sends_stance_with_formdata(client):
    """立场必须真的被提交：前端是手工构造 FormData 的，漏掉一行后端就收不到。"""
    html = client.get("/").text
    assert "fd.append('stance'" in html


@pytest.mark.parametrize("stance", ["party_a", "party_b", "both"])
def test_submit_persists_selected_stance(client, stance):
    token = csrf(client)
    resp = client.post(
        "/submit",
        data={"title": f"立场-{stance}", "csrf_token": token, "stance": stance},
        files=[("files", ("合同.docx", make_docx_bytes(), "application/octet-stream"))],
        follow_redirects=False,
    )
    assert resp.status_code == 303, resp.text
    session = database.get_session()
    task = session.query(models.Task).order_by(models.Task.id.desc()).first()
    assert task.stance == stance
    session.close()


def test_submit_without_stance_defaults_to_both(client):
    token = csrf(client)
    client.post(
        "/submit",
        data={"title": "没传立场", "csrf_token": token},
        files=[("files", ("合同.docx", make_docx_bytes(), "application/octet-stream"))],
        follow_redirects=False,
    )
    session = database.get_session()
    assert session.query(models.Task).order_by(models.Task.id.desc()).first().stance == "both"
    session.close()


def test_results_list_and_detail_show_stance(client):
    session = database.get_session()
    task = models.Task(title="甲方案件", status=models.TASK_DONE, stance=models.STANCE_PARTY_A)
    session.add(task)
    session.commit()
    tid = task.id
    session.add(models.Report(task_id=tid, stage=models.STAGE_STRATEGY, markdown="**思路**"))
    session.commit()
    session.close()

    listing = client.get("/results").text
    assert "立场" in listing
    assert stance_mod.STANCE_LABELS["party_a"] in listing

    detail = client.get(f"/results/{tid}").text
    assert "分析立场" in detail
    assert stance_mod.STANCE_LABELS["party_a"] in detail
    assert "本次分析立场" in detail


def test_exports_carry_stance(client, tmp_path):
    session = database.get_session()
    task = models.Task(title="导出立场", status=models.TASK_DONE, stance=models.STANCE_PARTY_B)
    session.add(task)
    session.commit()
    tid = task.id
    src = tmp_path / "合同.docx"
    src.write_bytes(b"placeholder")
    session.add(
        models.Attachment(task_id=tid, filename="合同.docx", stored_path=str(src), size=11)
    )
    for stage in models.STAGES:
        session.add(models.Report(task_id=tid, stage=stage, markdown=f"# {stage}"))
    session.commit()
    session.close()

    label = stance_mod.STANCE_LABELS["party_b"]

    # ZIP 的 tasks.json + 分析报告（包里只出 .docx，不再输出 Markdown）
    import docx as _docx

    with zipfile.ZipFile(io.BytesIO(client.get(f"/export/task/{tid}").content)) as zf:
        manifest = json.loads(zf.read("tasks.json").decode("utf-8"))
        report_docx = zf.read("2分析报告/任务分析报告.docx")
    assert manifest["tasks"][0]["stance"] == "party_b"
    assert manifest["tasks"][0]["stance_label"] == label
    assert any(label in p.text for p in _docx.Document(io.BytesIO(report_docx)).paragraphs)

    # 合并导出
    assert label in client.get(f"/export/task/{tid}/combined.md").text
    import docx

    doc = docx.Document(io.BytesIO(client.get(f"/export/task/{tid}/combined.docx").content))
    assert any(label in p.text for p in doc.paragraphs)

    # 单阶段导出
    single = client.get(f"/export/task/{tid}/strategy.md").text
    assert label in single


# --------------------------------------------------------------------------- #
# 4) 迁移：老库补列并给出可解释的默认值
# --------------------------------------------------------------------------- #
def test_migration_adds_stance_column_with_both_default():
    """模拟 v4 老库（task 表没有 stance 列）：迁移后补列，历史行全部为 both。"""
    import sqlite3

    from app import settings

    database.init_db()
    db_file = settings.db_path()

    conn = sqlite3.connect(str(db_file))
    conn.execute("DROP TABLE task")
    conn.execute(
        "CREATE TABLE task ("
        " id INTEGER PRIMARY KEY,"
        " title VARCHAR(200),"
        " status VARCHAR(20),"
        " created_at DATETIME,"
        " tokens_used INTEGER,"
        " redaction_count INTEGER,"
        " retry_count INTEGER)"
    )
    conn.execute(
        "INSERT INTO task (id, title, status, tokens_used, redaction_count, retry_count)"
        " VALUES (1, '老任务', 'done', 0, 0, 0)"
    )
    conn.execute("PRAGMA user_version=4")
    conn.commit()
    conn.close()

    version = database.apply_migrations(db_file)
    assert version >= 5

    conn = sqlite3.connect(str(db_file))
    cols = {row[1] for row in conn.execute("PRAGMA table_info(task)")}
    stance = conn.execute("SELECT stance FROM task WHERE id = 1").fetchone()[0]
    conn.close()

    assert "stance" in cols
    assert stance == "both", "历史任务应补成 both，而不是任一方立场"
    assert database.apply_migrations(db_file) == version, "迁移必须幂等"
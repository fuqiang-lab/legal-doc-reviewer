"""pipeline 测试：三阶段编排、脱敏前置、JSON 容错、降级路径。全部用假 LLM，不联网、不耗 token。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from app import database, models
from app.services import pipeline as pipeline_mod
from app.services.llm_client import LLMCallResult, parse_json_loose

ID_CARD = "110101199003078234"
PHONE = "13812345678"


# --------------------------------------------------------------------------- #
# 假 LLM
# --------------------------------------------------------------------------- #
class FakeLLM:
    """记录每次请求体；按阶段返回预设 JSON。"""

    def __init__(self, responses: dict[str, Any] | None = None) -> None:
        self.calls: list[dict[str, Any]] = []
        self.responses = responses or {}
        self.fail_next: str | None = None

    def __call__(self, messages, *, model, temperature, max_tokens, timeout) -> LLMCallResult:
        text = messages[-1]["content"]
        if isinstance(text, list):
            text = "".join(part.get("text", "") for part in text if isinstance(part, dict))
        system = messages[0]["content"]
        if isinstance(system, list):
            system = "".join(part.get("text", "") for part in system if isinstance(part, dict))
        # 用 system 提示词里"必须输出如下 JSON 结构"之前的阶段说明判别阶段：
        # summarize 开头是「请阅读以下材料」，legal_basis 是「请整理案件涉及的法律规定」，
        # strategy 是「请给出应诉思路」。这里按出现顺序取第一次命中的标记。
        keys = {"summarize": "请阅读以下材料", "legal_basis": "法律规范", "strategy": "应诉思路"}
        stage = min(
            (k for k in keys if True),  # 占位保持顺序
            key=lambda k: system.find(keys[k]) if system.find(keys[k]) >= 0 else 10**9,
        )
        if system.find(keys[stage]) < 0:
            stage = "summarize"
        self.calls.append({"text": text, "system": system, "stage": stage, "model": model})
        payload = self.responses.get(stage, {})
        if isinstance(payload, Exception):
            return LLMCallResult(ok=False, error=f"假异常：{payload}")
        content = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
        return LLMCallResult(
            ok=True,
            content=content,
            raw=content,
            prompt_tokens=100,
            completion_tokens=50,
            model=model,
        )

    @property
    def full_text(self) -> str:
        return "\n".join(c["text"] for c in self.calls)


DEFAULT_RESPONSES = {
    "summarize": {
        "summary": "原告主张被告拖欠货款。",
        "disputes": ["货款是否已支付"],
        "timeline": [{"date": "2023-01-01", "event": "签订合同"}],
        "key_facts": ["合同约定 30 日付款"],
        "parties": [{"name": "ZS", "role": "原告"}],
        "amounts": ["120000 元"],
        "missing_info": [],
    },
    "legal_basis": {
        "laws": [
            {
                "law_name": "《中华人民共和国民法典》",
                "article": "第五百七十七条",
                "content": "当事人一方不履行合同义务的，应当承担继续履行等违约责任。",
                "relevance": "违约责任",
                "source": "2021年1月1日施行",
                "confidence": "confirmed",
            }
        ],
        "verify_note": "无",
    },
    "strategy": {
        "positions": ["被告应付款"],
        "defense_arguments": [{"point": "已履行", "basis": "《民法典》第五百七十七条"}],
        "evidence_directions": [{"item": "转账记录", "purpose": "证明已付款"}],
        "risks": [{"risk": "证据不足", "level": "高", "mitigation": "补充银行流水"}],
        "next_steps": ["收齐证据"],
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
    session.add(
        models.LLMSettings(
            id=1,
            max_workers=1,
            redact_enabled=True,
            store_original=True,
        )
    )
    session.commit()
    # 模型的接口/密钥参数已迁到 model_config，这里写一条激活模型
    from conftest import seed_active_model

    seed_active_model(
        session,
        model_type=models.MODEL_TYPE_TEXT,
        context_window=8000,
        max_tokens=1024,
        temperature=0.2,
        req_timeout=30,
    )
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


def create_task(files: list[tuple[str, Path]], title: str = "测试案件") -> int:
    session = database.get_session()
    task = models.Task(title=title, status=models.TASK_PENDING)
    session.add(task)
    session.commit()
    for name, path in files:
        session.add(
            models.Attachment(
                task_id=task.id,
                filename=name,
                stored_path=str(path),
                size=path.stat().st_size if path.exists() else 0,
                mime="",
            )
        )
    session.commit()
    tid = task.id
    session.close()
    return tid


# --------------------------------------------------------------------------- #
# 核心：脱敏必须在请求体之前
# --------------------------------------------------------------------------- #
def test_request_body_never_contains_raw_sensitive_data(env):
    secret_text = f"原告张三，身份证 {ID_CARD}，电话 {PHONE}。欠货款 12 万元。"
    doc = make_docx(env / "起诉状.docx", secret_text)
    tid = create_task([("起诉状.docx", doc)])
    fake = FakeLLM(DEFAULT_RESPONSES)

    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)

    assert result.ok is True, result.error
    assert fake.calls, "应至少调用一次模型"
    for secret in (ID_CARD, PHONE):
        assert secret not in fake.full_text, f"请求体泄露了 {secret}"
    assert "[身份证#1]" in fake.full_text, "请求体应包含脱敏占位符"
    assert result.redaction_count >= 2


def test_request_body_never_contains_raw_person_name(env):
    """人名同样不得进入请求体：应已被替换为拼音首字母化名。"""
    doc = make_docx(env / "起诉状.docx", f"原告张三，身份证 {ID_CARD}。")
    tid = create_task([("起诉状.docx", doc)])
    fake = FakeLLM(DEFAULT_RESPONSES)

    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)

    assert result.ok is True, result.error
    assert "张三" not in fake.full_text, "原文人名不得进入 LLM 请求体"
    assert "ZS" in fake.full_text, "请求体应包含人名化名"


def test_masked_text_is_what_gets_persisted(env):
    doc = make_docx(env / "起诉状.docx", f"身份证 {ID_CARD}")
    tid = create_task([("起诉状.docx", doc)])
    fake = FakeLLM(DEFAULT_RESPONSES)
    pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)

    session = database.get_session()
    texts = session.scalars(select_all(models.ExtractedText)).all()
    assert texts, "应写入脱敏文本"
    for row in texts:
        assert ID_CARD not in row.text_masked
        assert "[身份证#1]" in row.text_masked
    records = session.scalars(select_all(models.RedactionRecord)).all()
    assert records and records[0].kind == "身份证"
    assert len(records[0].origin_snippet) <= 20
    session.close()


def select_all(model):
    from sqlalchemy import select

    return select(model)


# --------------------------------------------------------------------------- #
# 三阶段
# --------------------------------------------------------------------------- #
def test_three_stages_in_order_and_reports_persisted(env):
    doc = make_docx(env / "材料.docx", "合同纠纷材料正文。")
    tid = create_task([("材料.docx", doc)])
    fake = FakeLLM(DEFAULT_RESPONSES)
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)

    assert [s.stage for s in result.stages] == list(models.STAGES)
    assert all(s.ok for s in result.stages)

    session = database.get_session()
    stage_names = [
        r.stage
        for r in session.scalars(select_all(models.Report)).all()
    ]
    assert stage_names == list(models.STAGES), f"报告应三阶段落库：{stage_names}"

    task = session.get(models.Task, tid)
    assert task.llm_model == "fake-model"
    assert task.tokens_used == 450  # 3 阶段 × (100+50)
    session.close()


def test_legal_basis_markdown_marks_unconfirmed_items(env, tmp_path, monkeypatch):
    """模型自评 to_verify：即使库中条号与原文核验通过，仍须保留「存疑」提示。

    法规库现在是外部资源，测试里显式指定一个临时库（不再依赖项目内 lawdb/）。
    """
    monkeypatch.setenv("LDR_LAW_MD_DIR", str(make_law_library(tmp_path)))
    doc = make_docx(env / "材料.docx", "材料正文。")
    tid = create_task([("材料.docx", doc)])
    responses = json.loads(json.dumps(DEFAULT_RESPONSES))
    responses["legal_basis"]["laws"][0]["confidence"] = "to_verify"
    fake = FakeLLM(responses)
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)
    legal = next(s for s in result.stages if s.stage == "legal_basis")
    # 模型自评 to_verify：即使法规库核验通过条号与原文，
    # 「该条是否适用于本案」仍须人工确认，报告中必须保留这一提示。
    assert "存疑" in legal.markdown
    assert "已核验" in legal.markdown


# --------------------------------------------------------------------------- #
# 降级路径
# --------------------------------------------------------------------------- #
def test_non_json_output_degrades_to_text_report(env):
    doc = make_docx(env / "材料.docx", "材料正文。")
    tid = create_task([("材料.docx", doc)])
    fake = FakeLLM({**DEFAULT_RESPONSES, "summarize": "这不是 JSON，只是普通文字。"})
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)
    summary = result.stages[0]
    assert summary.ok
    assert "未能解析为 JSON" in summary.markdown
    assert "这不是 JSON" in summary.markdown


def test_stage_failure_recorded_but_task_success(env):
    doc = make_docx(env / "材料.docx", "材料正文。")
    tid = create_task([("材料.docx", doc)])
    responses = json.loads(json.dumps(DEFAULT_RESPONSES))
    responses["legal_basis"] = RuntimeError("上游 502")
    fake = FakeLLM(responses)
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)
    assert result.ok is True
    legal = next(s for s in result.stages if s.stage == "legal_basis")
    assert legal.ok is False
    assert "502" in legal.error


def test_all_stages_fail_marks_failure(env):
    doc = make_docx(env / "材料.docx", "材料正文。")
    tid = create_task([("材料.docx", doc)])
    fake = FakeLLM({k: RuntimeError("全挂") for k in ("summarize", "legal_basis", "strategy")})
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)
    assert result.ok is False
    assert "全部阶段均失败" in result.error


class TruncatingLLM(FakeLLM):
    """第一次调用返回被截断的 JSON（finish_reason=length），重试时返回完整 JSON。

    复现"附件多了以后 legal_basis 的 laws 超长被 max_tokens 截断"的线上故障。
    """

    def __init__(self, responses: dict[str, Any], truncate_stage: str = "legal_basis") -> None:
        super().__init__(responses)
        self.truncate_stage = truncate_stage
        self.max_tokens_seen: dict[str, list[int]] = {}
        self._truncated_done = False

    def __call__(self, messages, *, model, temperature, max_tokens, timeout) -> LLMCallResult:
        result = super().__call__(
            messages, model=model, temperature=temperature, max_tokens=max_tokens, timeout=timeout
        )
        stage = self.calls[-1]["stage"]
        self.max_tokens_seen.setdefault(stage, []).append(max_tokens)
        if stage == self.truncate_stage and not self._truncated_done:
            self._truncated_done = True
            return LLMCallResult(
                ok=True,
                content=result.content[: max(len(result.content) // 2, 10)],
                raw=result.raw,
                prompt_tokens=result.prompt_tokens,
                completion_tokens=max_tokens,
                model=model,
                finish_reason="length",
            )
        return result


def test_truncated_output_is_retried_with_bigger_max_tokens(env):
    """输出被 max_tokens 截断时应自动重试一次，且重试预算更大，最终拿到可解析的 JSON。"""
    doc = make_docx(env / "材料.docx", "材料正文。")
    tid = create_task([("材料.docx", doc)])
    fake = TruncatingLLM(DEFAULT_RESPONSES)
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)

    legal = next(s for s in result.stages if s.stage == "legal_basis")
    assert legal.ok is True
    assert legal.parsed is not None, "重试后应解析出 JSON"
    assert "未能解析为 JSON" not in legal.markdown
    assert "截断" not in legal.markdown

    budgets = fake.max_tokens_seen["legal_basis"]
    assert len(budgets) == 2, f"legal_basis 应调用两次（截断后重试），实际 {budgets}"
    assert budgets[1] > budgets[0], f"重试的 max_tokens 必须更大：{budgets}"
    assert any("截断" in n for n in result.notes)


class AlwaysTruncatingLLM(FakeLLM):
    """始终返回截断输出：降级文案必须说清是截断，而不是"模型输出非 JSON"。"""

    def __call__(self, messages, *, model, temperature, max_tokens, timeout) -> LLMCallResult:
        result = super().__call__(
            messages, model=model, temperature=temperature, max_tokens=max_tokens, timeout=timeout
        )
        if self.calls[-1]["stage"] != "legal_basis":
            return result
        return LLMCallResult(
            ok=True,
            content=result.content[: max(len(result.content) // 2, 10)],
            raw=result.raw,
            prompt_tokens=100,
            completion_tokens=max_tokens,
            model=model,
            finish_reason="length",
        )


def test_truncated_output_reports_truncation_not_module_json(env):
    doc = make_docx(env / "材料.docx", "材料正文。")
    tid = create_task([("材料.docx", doc)])
    fake = AlwaysTruncatingLLM(DEFAULT_RESPONSES)
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)

    legal = next(s for s in result.stages if s.stage == "legal_basis")
    assert "截断" in legal.markdown
    assert "最大输出 token" in legal.markdown
    note = "\n".join(result.notes)
    assert "截断" in note
    assert "finish_reason=length" in note


def test_doc_failure_does_not_stop_task(env):
    """验收 A9 的流水线侧：.doc 失败，其他附件正常，任务仍可 done。"""
    from app import settings

    real_doc = settings.attachments_dir() / "旧.doc"
    real_doc.parent.mkdir(parents=True, exist_ok=True)
    real_doc.write_bytes(b"\xd0\xcf\x11\xe0 fake")
    docx_ok = make_docx(env / "正常.docx", "正常材料的正文内容。")
    tid = create_task([("旧.doc", real_doc), ("正常.docx", docx_ok)])

    fake = FakeLLM(DEFAULT_RESPONSES)
    result = pipeline_mod.run_pipeline(
        tid, database.get_session, call_llm_fn=fake, soffice_path=""
    )
    assert result.ok is True

    session = database.get_session()
    atts = {a.filename: a for a in session.scalars(select_all(models.Attachment)).all()}
    assert atts["旧.doc"].extract_status == models.EXTRACT_FAILED
    assert "LibreOffice" in (atts["旧.doc"].extract_error or "")
    assert atts["正常.docx"].extract_status == models.EXTRACT_OK
    session.close()


def test_image_skipped_listed_in_warnings(env):
    from PIL import Image

    img = env / "证据.png"
    Image.new("RGB", (32, 32), "white").save(str(img))
    doc = make_docx(env / "材料.docx", "材料正文。")
    tid = create_task([("证据.png", img), ("材料.docx", doc)])
    fake = FakeLLM(DEFAULT_RESPONSES)
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)

    session = database.get_session()
    att = session.scalars(
        select_all(models.Attachment).where(models.Attachment.filename == "证据.png")
    ).one()
    assert att.extract_status == models.EXTRACT_SKIPPED
    session.close()

    warnings = pipeline_mod.build_warnings_block(
        session.scalars(select_all(models.Attachment)).all()
    ) if False else None
    session2 = database.get_session()
    warnings = pipeline_mod.build_warnings_block(session2.scalars(select_all(models.Attachment)).all())
    session2.close()
    joined = "\n".join(warnings)
    assert "图片附件未参与分析" in joined
    assert "证据.png" in joined


def test_disabled_stage_is_marked(env):
    doc = make_docx(env / "材料.docx", "材料正文。")
    tid = create_task([("材料.docx", doc)])
    session = database.get_session()
    tpl = session.scalars(
        select_all(models.PromptTemplate).where(models.PromptTemplate.key == "strategy")
    ).one()
    tpl.enabled = False
    session.commit()
    session.close()

    fake = FakeLLM(DEFAULT_RESPONSES)
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)
    strategy = next(s for s in result.stages if s.stage == "strategy")
    assert strategy.ok is False
    assert "禁用" in strategy.markdown


def test_missing_task_returns_error(env):
    result = pipeline_mod.run_pipeline(9999, database.get_session, call_llm_fn=FakeLLM())
    assert result.ok is False
    assert "不存在" in result.error


# --------------------------------------------------------------------------- #
# JSON 容错
# --------------------------------------------------------------------------- #
def test_parse_json_loose_variants():
    assert parse_json_loose('{"a": 1}')[0] == {"a": 1}
    assert parse_json_loose('```json\n{"a": 1}\n```')[0] == {"a": 1}
    assert parse_json_loose('前言 {"a": 1} 后续')[0] == {"a": 1}
    assert parse_json_loose('{"a": 1,}')[0] == {"a": 1}
    obj, err = parse_json_loose("完全不是 JSON")
    assert obj is None and err


def test_prompt_templates_created_and_editable(env):
    session = database.get_session()
    rows = session.scalars(select_all(models.PromptTemplate)).all()
    keys = {r.key for r in rows}
    assert keys == {"summarize", "legal_basis", "strategy"}
    legal = next(r for r in rows if r.key == "legal_basis")
    assert "待核实" in legal.content, "反幻觉要求必须写进 legal_basis 提示词"
    assert "法律全称" in legal.content
    session.close()


# --------------------------------------------------------------------------- #
# 法规库核验
# --------------------------------------------------------------------------- #
def make_law_library(tmp_path: Path) -> Path:
    """造一个只含民法典的法规库，用于核验接入测试。"""
    import json as _json

    root = tmp_path / "laws-md"
    (root / "民法商法").mkdir(parents=True)
    md = root / "民法商法" / "中华人民共和国民法典.md"
    md.write_text(
        "# 中华人民共和国民法典\n\n"
        "### 第五百七十七条\n"
        "当事人一方不履行合同义务或者履行合同义务不符合约定的，"
        "应当承担继续履行、采取补救措施或者赔偿损失等违约责任。\n",
        encoding="utf-8",
    )
    index = {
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
    }
    (root / "_index.json").write_text(_json.dumps(index, ensure_ascii=False), encoding="utf-8")
    return root


def test_law_library_verifies_confirmed_citation(env, tmp_path, monkeypatch):
    """库中能查到且内容一致时，报告应显示「已核验」。"""
    monkeypatch.setenv("LDR_LAW_MD_DIR", str(make_law_library(tmp_path)))
    doc = make_docx(env / "材料.docx", "合同纠纷材料正文。")
    tid = create_task([("材料.docx", doc)])

    responses = json.loads(json.dumps(DEFAULT_RESPONSES))
    responses["legal_basis"]["laws"] = [
        {
            "law_name": "中华人民共和国民法典",
            "article": "第五百七十七条",
            "content": "当事人一方不履行合同义务或者履行合同义务不符合约定的，应当承担继续履行、采取补救措施或者赔偿损失等违约责任。",
            "relevance": "违约责任",
            "source": "2021年1月1日施行",
            "confidence": "confirmed",
        }
    ]
    fake = FakeLLM(responses)
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)
    legal = next(s for s in result.stages if s.stage == "legal_basis")
    assert "已核验" in legal.markdown
    assert "全部通过法规库核验" in "\n".join(result.notes)


def test_law_library_flags_citation_not_in_library(env, tmp_path, monkeypatch):
    """库中查不到的引用必须标待核实，不能沿用模型自报的 confirmed。"""
    monkeypatch.setenv("LDR_LAW_MD_DIR", str(make_law_library(tmp_path)))
    doc = make_docx(env / "材料.docx", "合同纠纷材料正文。")
    tid = create_task([("材料.docx", doc)])

    responses = json.loads(json.dumps(DEFAULT_RESPONSES))
    responses["legal_basis"]["laws"] = [
        {
            "law_name": "中华人民共和国反垄断法",
            "article": "第一条",
            "content": "为了预防和制止垄断行为，制定本法。",
            "relevance": "编造的法条",
            "source": "虚构",
            "confidence": "confirmed",  # 模型自称确认，但库里没有
        }
    ]
    fake = FakeLLM(responses)
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)
    legal = next(s for s in result.stages if s.stage == "legal_basis")
    assert "待核实" in legal.markdown
    assert "库中无此法" in legal.markdown


def test_law_library_replaces_content_on_mismatch(env, tmp_path, monkeypatch):
    """条号对但内容记串时，应改用库中原文并单列差异。"""
    monkeypatch.setenv("LDR_LAW_MD_DIR", str(make_law_library(tmp_path)))
    doc = make_docx(env / "材料.docx", "合同纠纷材料正文。")
    tid = create_task([("材料.docx", doc)])

    responses = json.loads(json.dumps(DEFAULT_RESPONSES))
    responses["legal_basis"]["laws"] = [
        {
            "law_name": "中华人民共和国民法典",
            "article": "第五百七十七条",
            "content": "当事人可以约定一方违约时应当向对方支付一定能数额的违约金，也可以约定损失赔偿额的计算方法。",
            "relevance": "违约责任",
            "source": "2021年1月1日施行",
            "confidence": "confirmed",
        }
    ]
    fake = FakeLLM(responses)
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)
    legal = next(s for s in result.stages if s.stage == "legal_basis")
    assert "与库中原文不符" in legal.markdown
    assert "库中原文" in legal.markdown


def test_missing_law_library_marks_all_unverified(env, tmp_path, monkeypatch):
    """法规库不存在时，绝不能把引用标成已核验。"""
    monkeypatch.setenv("LDR_LAW_MD_DIR", str(tmp_path / "不存在的库"))
    doc = make_docx(env / "材料.docx", "合同纠纷材料正文。")
    tid = create_task([("材料.docx", doc)])
    fake = FakeLLM(DEFAULT_RESPONSES)
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)
    legal = next(s for s in result.stages if s.stage == "legal_basis")
    assert "已核验" not in legal.markdown
    assert "法规库未建立" in "\n".join(result.notes)


# --------------------------------------------------------------------------- #
# 两条通道：本地模型读原文 / 云端模型读脱敏文本
# --------------------------------------------------------------------------- #
def _set_runtime(runtime: str) -> None:
    session = database.get_session()
    row = session.query(models.ModelConfig).filter_by(is_active=True).one()
    row.runtime = runtime
    session.commit()
    session.close()


def test_cloud_model_never_receives_raw_text(env):
    """云端模型（默认）绝不能收到原文——红线 3 的第一半。"""
    _set_runtime(models.MODEL_RUNTIME_CLOUD)
    doc = make_docx(env / "起诉状.docx", f"原告张三，身份证 {ID_CARD}，电话 {PHONE}。")
    tid = create_task([("起诉状.docx", doc)])
    fake = FakeLLM(DEFAULT_RESPONSES)

    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)

    assert result.ok, result.error
    for secret in (ID_CARD, PHONE, "张三"):
        assert secret not in fake.full_text, f"云端模型请求体泄露了 {secret}"
    assert any("脱敏文本" in n for n in result.notes)


def test_local_model_receives_raw_text(env):
    """本地模型（内网）允许原文：三步报告直接给用户看真实姓名与证件号。"""
    _set_runtime(models.MODEL_RUNTIME_LOCAL)
    doc = make_docx(env / "起诉状.docx", f"原告张三，身份证 {ID_CARD}，电话 {PHONE}。")
    tid = create_task([("起诉状.docx", doc)])
    fake = FakeLLM(DEFAULT_RESPONSES)

    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)

    assert result.ok, result.error
    assert "张三" in fake.full_text, "本地模型应收到原文"
    assert ID_CARD in fake.full_text
    assert any("原文" in n for n in result.notes)


def test_raw_text_is_never_persisted_even_for_local_model(env):
    """即便走本地原文通道，入库的仍只有脱敏文本（红线 2：原文用完即弃）。"""
    _set_runtime(models.MODEL_RUNTIME_LOCAL)
    doc = make_docx(env / "起诉状.docx", f"原告张三，身份证 {ID_CARD}。")
    tid = create_task([("起诉状.docx", doc)])
    fake = FakeLLM(DEFAULT_RESPONSES)
    pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)

    session = database.get_session()
    rows = session.scalars(select_all(models.ExtractedText)).all()
    assert rows, "脱敏文本应入库"
    for row in rows:
        assert ID_CARD not in row.text_masked
        assert "张三" not in row.text_masked
    session.close()


def test_unknown_runtime_defaults_to_cloud(env):
    """没标注运行位置的模型按云端处理（fail-safe），宁可多脱敏。"""
    _set_runtime("")
    doc = make_docx(env / "起诉状.docx", f"原告张三，身份证 {ID_CARD}。")
    tid = create_task([("起诉状.docx", doc)])
    fake = FakeLLM(DEFAULT_RESPONSES)
    pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)

    assert "张三" not in fake.full_text
    assert ID_CARD not in fake.full_text


def test_masked_copy_is_generated_for_each_attachment(env):
    """附件脱敏副本必须真的产出，且副本里没有原文。"""
    doc = make_docx(env / "起诉状.docx", f"原告张三，身份证 {ID_CARD}，电话 {PHONE}。")
    tid = create_task([("起诉状.docx", doc)])
    fake = FakeLLM(DEFAULT_RESPONSES)
    pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)

    session = database.get_session()
    att = session.scalars(select_all(models.Attachment)).one()
    masked_path = att.masked_path
    session.close()

    assert masked_path, f"应生成脱敏副本，失败原因："
    target = Path(masked_path)
    assert target.exists()
    assert target.name == "起诉状.masked.docx"

    import docx

    text = "\n".join(p.text for p in docx.Document(str(target)).paragraphs)
    assert ID_CARD not in text
    assert "张三" not in text
    assert "[身份证#1]" in text


def test_masked_copy_failure_is_recorded(env):
    """脱敏副本生成失败必须留痕，不能静默跳过（红线 4）。"""
    corrupt = env / "坏文件.docx"
    corrupt.write_bytes(b"not a docx")
    tid = create_task([("坏文件.docx", corrupt)])
    fake = FakeLLM(DEFAULT_RESPONSES)

    pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)

    session = database.get_session()
    att = session.scalars(select_all(models.Attachment)).one()
    masked_error = att.masked_error
    session.close()
    assert masked_error, "解析失败的附件也要写清为什么没有脱敏副本"


def test_redaction_disabled_produces_no_fake_masked_copy(env):
    """关闭脱敏开关时不得产出"名为脱敏、实为原文"的副本——那种文件送去云端更危险。"""
    doc = make_docx(env / "起诉状.docx", f"原告张三，身份证 {ID_CARD}。")
    tid = create_task([("起诉状.docx", doc)])

    session = database.get_session()
    cfg = session.get(models.LLMSettings, 1)
    cfg.redact_enabled = False
    session.commit()
    session.close()

    fake = FakeLLM(DEFAULT_RESPONSES)
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)

    session = database.get_session()
    att = session.scalars(select_all(models.Attachment)).one()
    masked_path, masked_error = att.masked_path, att.masked_error
    session.close()

    assert masked_path is None, "开关关闭时不应产出脱敏副本"
    assert masked_error and "关闭脱敏开关" in masked_error
    assert any("请勿把原件提交给云端" in n for n in result.notes)


# --------------------------------------------------------------------------- #
# 内置提示词升级：老库里「没人改过的旧默认」必须自动跟上当前版本
# --------------------------------------------------------------------------- #
# 旧版 summarize 里那句与拼音化名策略冲突的话（v1 原文片段）
V1_SUMMARIZE_MARKER = "当事人姓名、公司名称是分析所必需的，请原样保留，不要替换。"


def test_stale_default_prompt_is_upgraded(env):
    """回归：老部署的 summarize 停在 v1（无 stance_note、要求姓名原样保留）。

    这会让「代表甲方」的报告永远不输出「立场对应」，还会让模型抱怨
    材料里没有真实姓名。启动时必须自动升级，否则新功能等于没上线。
    """
    session = database.get_session()
    row = session.query(models.PromptTemplate).filter_by(key="summarize").one()
    row.content = "旧版默认：" + V1_SUMMARIZE_MARKER
    session.commit()

    upgraded = pipeline_mod.ensure_default_prompts(session)

    assert "summarize" in upgraded
    row = session.query(models.PromptTemplate).filter_by(key="summarize").one()
    assert "stance_note" in row.content, "升级后必须带立场对应字段"
    assert "原样保留，不要替换" not in row.content, "冲突的脱敏指令必须消失"
    session.close()


def test_edited_prompt_is_never_overwritten(env):
    """人工改过的提示词是用户的资产：不等于任何历史内置版本时不许覆盖。"""
    session = database.get_session()
    row = session.query(models.PromptTemplate).filter_by(key="strategy").one()
    edited = "我自己写的第三阶段提示词：只输出 JSON。"
    row.content = edited
    session.commit()

    upgraded = pipeline_mod.ensure_default_prompts(session)

    assert upgraded == []
    row = session.query(models.PromptTemplate).filter_by(key="strategy").one()
    assert row.content == edited
    session.close()


def test_legacy_hash_registry_upgrades_matching_content(env, monkeypatch):
    """按指纹识别历史内置版本：命中 ``LEGACY_CONTENT_HASHES`` 的内容会被升级。"""
    from app.services import default_prompts

    legacy = "某个历史内置版本正文（测试用）"
    monkeypatch.setitem(
        default_prompts.LEGACY_CONTENT_HASHES,
        "legal_basis",
        frozenset({default_prompts.content_hash(legacy)}),
    )
    session = database.get_session()
    row = session.query(models.PromptTemplate).filter_by(key="legal_basis").one()
    row.content = legacy
    session.commit()

    upgraded = pipeline_mod.ensure_default_prompts(session)
    assert "legal_basis" in upgraded
    # 幂等：再跑一次不再算升级
    assert pipeline_mod.ensure_default_prompts(session) == []
    row = session.query(models.PromptTemplate).filter_by(key="legal_basis").one()
    assert "by_party" in row.content
    session.close()


# --------------------------------------------------------------------------- #
# 法规库路径来源：后台配置优先，环境变量兜底
# --------------------------------------------------------------------------- #
def test_db_law_dir_wins_over_env(env, tmp_path, monkeypatch):
    """后台配置的法规库必须优先于环境变量，否则设置页的目录选择器形同只读。

    环境变量这里故意指向不存在的目录：若实现退回「环境变量优先」，
    引用就无法核验，报告里不会出现「已核验」。
    """
    lib = make_law_library(tmp_path)
    monkeypatch.setenv("LDR_LAW_MD_DIR", str(tmp_path / "不存在的库"))

    session = database.get_session()
    cfg = session.get(models.LLMSettings, 1)
    cfg.law_md_dir = str(lib)
    session.commit()
    session.close()

    doc = make_docx(env / "材料.docx", "材料正文。")
    tid = create_task([("材料.docx", doc)])
    fake = FakeLLM(DEFAULT_RESPONSES)
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=fake)

    legal = next(s for s in result.stages if s.stage == "legal_basis")
    assert "已核验" in legal.markdown
    assert not any("法规库不可用" in n for n in result.notes), result.notes
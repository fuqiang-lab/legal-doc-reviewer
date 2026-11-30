"""图片附件在文本模型 / 多模态模型下的语义差异测试。

要点：
* 文本模型：图片 `skipped` 且**出现在告警区**（真的没参与分析）；
* 多模态模型：图片同样 `skipped`（没有文字层），但**不进入告警区**（图片已送模型）；
* 两种情况下 `extract_error` 的文案都不能自相矛盾。
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from PIL import Image

from app import database, models
from app.services import pipeline as pipeline_mod
from app.services.llm_client import LLMCallResult


class RecordingLLM:
    def __init__(self) -> None:
        self.has_image: list[bool] = []

    def __call__(self, messages, *, model, temperature, max_tokens, timeout) -> LLMCallResult:
        content = messages[-1]["content"]
        self.has_image.append(
            isinstance(content, list) and any(isinstance(p, dict) and p.get("type") == "image_url" for p in content)
        )
        return LLMCallResult(
            ok=True, content=json.dumps({"summary": "假摘要"}, ensure_ascii=False), raw="{}", model=model
        )


@pytest.fixture()
def env(tmp_path: Path):
    database.reset_engine()
    database.init_db()
    session = database.get_session()
    pipeline_mod.ensure_default_prompts(session)
    session.add(models.LLMSettings(id=1, max_workers=1))
    session.commit()
    from conftest import seed_active_model

    seed_active_model(session, model="m", model_type=models.MODEL_TYPE_TEXT)
    session.close()
    yield tmp_path
    database.reset_engine()


def _make_task(base: Path, model_type: str) -> int:
    img = base / "证据.png"
    Image.new("RGB", (32, 32), "white").save(str(img))
    session = database.get_session()
    session.query(models.ModelConfig).filter_by(is_active=True).one().model_type = model_type
    task = models.Task(title="图片语义", status=models.TASK_PENDING)
    session.add(task)
    session.commit()
    session.add(
        models.Attachment(task_id=task.id, filename="证据.png", stored_path=str(img), size=img.stat().st_size)
    )
    session.commit()
    tid = task.id
    session.close()
    return tid


def test_text_model_image_is_warned_and_not_sent(env):
    tid = _make_task(env, models.MODEL_TYPE_TEXT)
    llm = RecordingLLM()
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=llm)
    assert result.ok

    session = database.get_session()
    att = session.query(models.Attachment).one()
    warnings = "\n".join(pipeline_mod.build_warnings_block(session.query(models.Attachment).all()))
    session.close()

    assert att.extract_status == models.EXTRACT_SKIPPED
    assert "未参与分析" in (att.extract_error or ""), "文本模型下必须说清未参与分析"
    assert "图片附件未参与分析" in warnings, "必须出现在告警区"
    assert not any(llm.has_image), "文本模型不应发送图片"


def test_multimodal_image_is_sent_and_not_warned(env):
    tid = _make_task(env, models.MODEL_TYPE_MULTIMODAL)
    llm = RecordingLLM()
    result = pipeline_mod.run_pipeline(tid, database.get_session, call_llm_fn=llm)
    assert result.ok

    session = database.get_session()
    att = session.query(models.Attachment).one()
    warnings = "\n".join(pipeline_mod.build_warnings_block([att]))
    session.close()

    assert att.extract_status == models.EXTRACT_SKIPPED, "仍是无文字层"
    assert "送入模型看图" in (att.extract_error or ""), "文案应说明已送模型"
    assert "未参与分析" not in warnings, "多模态下不应告警为未参与"
    assert any(llm.has_image), "多模态必须真的发送图片"
    assert llm.has_image[0] is True
    # 只有第一阶段带图片，后续阶段复用第一阶段的文字结论
    assert sum(llm.has_image) == 1
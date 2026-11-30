"""token 预算与优先级截断测试。"""

from __future__ import annotations

from app.services.budget import (
    ATTACH_SEPARATOR,
    CHARS_PER_TOKEN,
    chars_for_tokens,
    count_tokens,
    fit_to_budget,
    split_attachment_blocks,
)


def test_token_calibration_constant():
    """标定系数来自参照项目实测，不得随意改动。"""
    assert CHARS_PER_TOKEN == 0.85


def test_count_tokens_conservative():
    text = "中" * 850
    assert count_tokens(text) == 1001  # 850/0.85 + 1
    assert count_tokens("") == 0
    assert chars_for_tokens(1000) == 850


def test_no_truncation_when_within_budget():
    result = fit_to_budget("模板", "正文" * 100, context_window=8000, max_tokens=1024)
    assert not result.truncated
    assert result.text == "正文" * 100
    assert result.dropped_attachments == 0
    assert result.truncated_chars == 0


def test_attachments_dropped_before_body_truncation():
    body = "正文" * 100 + ATTACH_SEPARATOR + "附件一" * 100 + ATTACH_SEPARATOR + "附件二" * 500
    result = fit_to_budget("模板", body, context_window=2000, max_tokens=200)
    assert result.dropped_attachments >= 1, "应先整块丢弃附件"
    assert "正文" in result.text, "主文本应保留"
    assert result.truncated
    assert any("丢弃" in n for n in result.notes)


def test_body_truncated_from_tail():
    body = "开头重要内容。" + "填充" * 2000
    result = fit_to_budget("模板", body, context_window=1000, max_tokens=200)
    assert result.truncated
    assert result.text.startswith("开头重要内容。"), "应从尾部截断，保留开头"
    assert result.truncated_chars > 0
    assert any("截断" in n for n in result.notes)


def test_prompt_template_never_truncated():
    prompt = "系统提示词" * 500
    result = fit_to_budget(prompt, "正文" * 100, context_window=1000, max_tokens=100)
    assert prompt not in result.text  # 返回的是正文，模板由调用方原样拼接
    assert result.truncated
    assert any("提示词模板" in n for n in result.notes)


def test_split_attachment_blocks():
    head, blocks = split_attachment_blocks("正文" + ATTACH_SEPARATOR + "A" + ATTACH_SEPARATOR + "B")
    assert head == "正文"
    assert len(blocks) == 2
    assert blocks[0].startswith("=== 附件")

    head2, blocks2 = split_attachment_blocks("只有正文")
    assert head2 == "只有正文"
    assert blocks2 == []


def test_estimated_tokens_matches_count():
    result = fit_to_budget("t", "字" * 85, context_window=8000, max_tokens=100)
    assert result.estimated_tokens == count_tokens(result.text)
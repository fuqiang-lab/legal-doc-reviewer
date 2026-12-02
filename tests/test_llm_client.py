"""``http_call_llm`` 的响应解析容错测试（不联网、不打真实 API）。

线上故障复现：推理模型返回的 message 里 ``content`` 缺失/为 null，旧版直接
``data["choices"][0]["message"]["content"]`` 会抛 KeyError，被包装成
「响应格式异常：'content'」，整个二阶段分析判失败。这里锁定修复后的行为。
"""

from __future__ import annotations

import json

import httpx
import pytest

from app.services import llm_client

MESSAGES = [{"role": "user", "content": "hi"}]


def _call_with(monkeypatch, payload: str, status: int = 200):
    """把 httpx.Client.post 换成固定响应，走真实的 http_call_llm 解析路径。"""

    class FakeResponse:
        def __init__(self) -> None:
            self.status_code = status
            self.text = payload

        def json(self):
            return json.loads(payload)

    class FakeClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *exc) -> bool:
            return False

        def post(self, url, json=None, headers=None):
            return FakeResponse()

    monkeypatch.setattr(httpx, "Client", FakeClient)
    return llm_client.http_call_llm(
        "http://fake/v1",
        "k",
        MESSAGES,
        model="fake-model",
        temperature=0.2,
        max_tokens=1024,
        timeout=10,
    )


def _envelope(message: dict, finish_reason: str = "stop") -> str:
    return json.dumps(
        {
            "id": "chatcmpl-x",
            "object": "chat.completion",
            "model": "fake-model",
            "choices": [{"index": 0, "message": message, "finish_reason": finish_reason}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 9},
        },
        ensure_ascii=False,
    )


def test_normal_content_is_parsed(monkeypatch):
    result = _call_with(monkeypatch, _envelope({"role": "assistant", "content": '{"laws": []}'}))

    assert result.ok is True
    assert result.content == '{"laws": []}'
    assert result.finish_reason == "stop"
    assert result.prompt_tokens == 7 and result.completion_tokens == 9


def test_missing_content_falls_back_to_reasoning_content(monkeypatch):
    """故障原样复现：message 里只有 reasoning_content，没有 content。"""
    payload = _envelope({"role": "assistant", "reasoning_content": '{"laws": [{"law_name": "民法典"}]}'})

    result = _call_with(monkeypatch, payload)

    assert result.ok is True, f"不应再报响应格式异常：{result.error}"
    assert "民法典" in result.content
    # 兜底路径必须留痕，不能让人误以为这是正常输出
    assert "reasoning_content" in result.error


def test_null_content_falls_back_to_reasoning_content(monkeypatch):
    """content 显式为 null 也要走兜底，而不是当成正常内容。"""
    payload = _envelope({"role": "assistant", "content": None, "reasoning_content": "思考过程"})

    result = _call_with(monkeypatch, payload)

    assert result.ok is True
    assert result.content == "思考过程"
    assert "reasoning_content" in result.error


def test_content_as_segments_is_joined(monkeypatch):
    """部分服务端把 content 返回成分段数组。"""
    payload = _envelope(
        {"role": "assistant", "content": [{"type": "text", "text": "a"}, {"type": "text", "text": "b"}]}
    )

    result = _call_with(monkeypatch, payload)

    assert result.ok is True
    assert result.content == "ab"
    assert result.error == ""


def test_no_usable_text_reports_readable_error(monkeypatch):
    """content 和 reasoning_content 都空时，错误信息要说清是什么情况。"""
    payload = _envelope({"role": "assistant", "content": None, "reasoning_content": ""})

    result = _call_with(monkeypatch, payload)

    assert result.ok is False
    assert "没有可用的正文" in result.error


def test_missing_choices_reports_readable_error(monkeypatch):
    payload = json.dumps({"id": "x", "object": "chat.completion"})

    result = _call_with(monkeypatch, payload)

    assert result.ok is False
    assert "choices" in result.error


def test_non_json_body_reports_readable_error(monkeypatch):
    result = _call_with(monkeypatch, "<html>502 Bad Gateway</html>")

    assert result.ok is False
    assert "不是合法 JSON" in result.error


def test_http_error_keeps_status_and_body(monkeypatch):
    result = _call_with(monkeypatch, '{"error": "bad key"}', status=401)

    assert result.ok is False
    assert "401" in result.error


@pytest.mark.parametrize("finish_reason", ["stop", "length", ""])
def test_finish_reason_passthrough(monkeypatch, finish_reason):
    payload = _envelope({"role": "assistant", "content": "{}"}, finish_reason=finish_reason)

    result = _call_with(monkeypatch, payload)

    assert result.finish_reason == finish_reason
    assert result.truncated is (finish_reason == "length")
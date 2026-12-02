"""OpenAI 兼容 LLM 调用。

* ``call_llm_fn`` 可注入：测试用假实现，**不消耗真实 token、可离线**（红线 5）。
* 真实实现只用 httpx 打 ``{api_url}/chat/completions``，兼容主流 OpenAI 协议服务。
* 返回结构统一为 :class:`LLMCallResult`，把"失败"也变成可记录的返回值而不是异常，
  这样 pipeline 才能把失败原因写进数据库与报告（不静默丢数据）。
"""

from __future__ import annotations

import base64
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Protocol


@dataclass(frozen=True)
class LLMCallResult:
    ok: bool
    content: str = ""
    raw: str = ""
    prompt_tokens: int = 0
    completion_tokens: int = 0
    model: str = ""
    error: str = ""
    elapsed_ms: int = 0
    # OpenAI 协议的结束原因：stop 为正常结束，length 表示触到 max_tokens 被截断。
    # 截断的 JSON 必然解析失败，必须单独识别，否则会被误报成"模型不听话"。
    finish_reason: str = ""

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens

    @property
    def truncated(self) -> bool:
        """输出是否因触达 max_tokens 而被截断。"""
        return self.finish_reason == "length"


# 注入点签名：call_llm_fn(messages, *, model, temperature, max_tokens, timeout) -> LLMCallResult
class CallLLMFn(Protocol):
    def __call__(
        self,
        messages: list[dict[str, Any]],
        *,
        model: str,
        temperature: float,
        max_tokens: int,
        timeout: int,
    ) -> LLMCallResult: ...


def image_to_data_url(path: Path) -> str:
    """图片转 base64 data URL，供多模态请求的 image_url 字段使用。"""
    from app.services.extract import guess_mime

    data = Path(path).read_bytes()
    mime = guess_mime(Path(path))
    return f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"


def build_messages(
    system_prompt: str,
    user_text: str,
    image_paths: list[Path] | None = None,
) -> list[dict[str, Any]]:
    """构造 OpenAI 兼容 messages；多模态时把图片放进 user.content 数组。"""
    if not image_paths:
        return [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_text},
        ]
    content: list[dict[str, Any]] = [{"type": "text", "text": user_text}]
    for p in image_paths:
        content.append({"type": "image_url", "image_url": {"url": image_to_data_url(p)}})
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": content},
    ]


def http_call_llm(
    api_url: str,
    api_key: str,
    messages: list[dict[str, Any]],
    *,
    model: str,
    temperature: float,
    max_tokens: int,
    timeout: int,
) -> LLMCallResult:
    """真实 HTTP 调用（生产路径）。异常全部转成 ``ok=False`` 的结果。"""
    import httpx

    url = api_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        if url.endswith("/v1"):
            url = url + "/chat/completions"
        else:
            url = url + "/v1/chat/completions"

    payload = {
        "model": model,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    started = time.monotonic()
    try:
        with httpx.Client(timeout=timeout) as client:
            resp = client.post(url, json=payload, headers=headers)
    except httpx.HTTPError as exc:
        return LLMCallResult(
            ok=False,
            error=f"请求失败：{type(exc).__name__}: {exc}",
            elapsed_ms=int((time.monotonic() - started) * 1000),
        )

    elapsed = int((time.monotonic() - started) * 1000)
    if resp.status_code >= 400:
        body = resp.text[:800]
        return LLMCallResult(
            ok=False,
            error=f"HTTP {resp.status_code}：{body}",
            elapsed_ms=elapsed,
        )
    try:
        data = resp.json()
    except ValueError as exc:
        return LLMCallResult(
            ok=False,
            error=f"响应不是合法 JSON：{exc}；原始响应 {resp.text[:400]}",
            elapsed_ms=elapsed,
        )
    if not isinstance(data, dict):
        return LLMCallResult(
            ok=False,
            error=f"响应结构异常（顶层不是对象）：{resp.text[:400]}",
            elapsed_ms=elapsed,
        )

    message = _first_message(data)
    if message is None:
        return LLMCallResult(
            ok=False,
            error=f"响应缺少 choices[0].message：{resp.text[:400]}",
            elapsed_ms=elapsed,
        )

    # 推理模型（如带 reasoning_content 的服务端）可能只返回思考过程、把正文放在
    # 别的字段，或 content 直接缺失/为 null。这里按优先级挑正文：
    # 1) content 为字符串且非空 → 正常路径；
    # 2) content 是分段数组（部分服务端返回 [{"type":"text","text":...}]）→ 拼接；
    # 3) 没有正文但有 reasoning_content → 用思考过程兜底，至少让下游能解析出法条，
    #    并在 error 里留痕，避免把"模型答了但字段不同"误报成"响应格式异常"。
    content = _pick_text(message, "content")
    if not content:
        content = _pick_text(message, "reasoning_content")
        if content:
            return LLMCallResult(
                ok=True,
                content=content,
                raw=resp.text,
                prompt_tokens=int((data.get("usage") or {}).get("prompt_tokens") or 0),
                completion_tokens=int((data.get("usage") or {}).get("completion_tokens") or 0),
                model=str(data.get("model") or model),
                elapsed_ms=elapsed,
                finish_reason=_finish_reason(data),
                error="模型只返回了 reasoning_content，正文为空；已用思考过程兜底，内容需人工核对",
            )
        return LLMCallResult(
            ok=False,
            error=(
                "响应中没有可用的正文（content 为空，reasoning_content 也为空）；"
                f"原始响应 {resp.text[:400]}"
            ),
            elapsed_ms=elapsed,
        )

    finish_reason = _finish_reason(data)
    usage = data.get("usage") or {}
    return LLMCallResult(
        ok=True,
        content=content,
        raw=resp.text,
        prompt_tokens=int(usage.get("prompt_tokens") or 0),
        completion_tokens=int(usage.get("completion_tokens") or 0),
        model=str(data.get("model") or model),
        elapsed_ms=elapsed,
        finish_reason=finish_reason,
    )


def _first_message(data: dict[str, Any]) -> dict[str, Any] | None:
    """取 ``choices[0].message``；结构不对时返回 None（由调用方给出可读错误）。"""
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices:
        return None
    message = choices[0].get("message") if isinstance(choices[0], dict) else None
    return message if isinstance(message, dict) else None


def _pick_text(message: dict[str, Any], key: str) -> str:
    """从 message 里取文本字段，兼容字符串与分段数组两种形态。"""
    value = message.get(key)
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                text = item.get("text")
                if isinstance(text, str):
                    parts.append(text)
        return "".join(parts).strip()
    return ""


def _finish_reason(data: dict[str, Any]) -> str:
    """取 ``choices[0].finish_reason``；缺失或格式不对时返回空串。"""
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        return ""
    return str(choices[0].get("finish_reason") or "")


def make_http_caller(api_url: str, api_key: str) -> CallLLMFn:
    """把 HTTP 调用包装成可注入的 ``call_llm_fn``。"""

    def _call(
        messages: list[dict[str, Any]],
        *,
        model: str,
        temperature: float,
        max_tokens: int,
        timeout: int,
    ) -> LLMCallResult:
        return http_call_llm(
            api_url,
            api_key,
            messages,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            timeout=timeout,
        )

    return _call


# --------------------------------------------------------------------------- #
# JSON 容错解析（参照项目经验：补尾逗号、转义未转义换行、提取 JSON 片段）
# --------------------------------------------------------------------------- #
_CODE_FENCE_RE = re.compile(r"^\s*```(?:json)?\s*(?P<body>.*?)\s*```\s*$", re.S | re.I)


def _strip_code_fence(text: str) -> str:
    m = _CODE_FENCE_RE.match(text)
    return m.group("body") if m else text


def _extract_json_span(text: str) -> str:
    starts = [i for i in (text.find("{"), text.find("[")) if i >= 0]
    if not starts:
        return text
    start = min(starts)
    open_ch = text[start]
    close_ch = "}" if open_ch == "{" else "]"
    end = text.rfind(close_ch)
    if end <= start:
        return text[start:]
    return text[start : end + 1]


def _remove_trailing_commas(text: str) -> str:
    return re.sub(r",\s*([}\]])", r"\1", text)


def parse_json_loose(text: str) -> tuple[Any | None, str]:
    """尽力把模型输出解析成 JSON。返回 (对象, 错误信息)。"""
    if not text or not text.strip():
        return None, "模型返回空内容"
    candidate = _extract_json_span(_strip_code_fence(text).strip())

    attempts = [
        candidate,
        _remove_trailing_commas(candidate),
        # 未转义换行：把字符串值内部的裸换行转义
        re.sub(r"(?<=[^\\])\n", r"\\n", _remove_trailing_commas(candidate)),
    ]
    last_error = ""
    for attempt in attempts:
        try:
            return json.loads(attempt), ""
        except (json.JSONDecodeError, ValueError) as exc:
            last_error = str(exc)
    return None, f"JSON 解析失败（已尝试容错修复）：{last_error}"


def ensure_caller(call_llm_fn: CallLLMFn | None) -> CallLLMFn:
    """未注入时必须显式报错，避免测试意外打到真实 API。"""
    if call_llm_fn is None:
        raise RuntimeError("未提供 call_llm_fn，pipeline 需要显式注入（测试请用假实现）")
    return call_llm_fn


def default_sleep(seconds: float) -> None:
    time.sleep(seconds)


SleepFn = Callable[[float], None]
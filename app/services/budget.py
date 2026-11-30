"""token 预算与优先级截断（纯函数，无 DB / 无网络依赖）。

标定来源：参照项目 legal-mail-router 用 10000 字真实中文语料实测，
``CHARS_PER_TOKEN = 0.85`` 即「1 token ≈ 0.85 个中文字符」。宁可高估 token，
也不能按 1.5 之类的系数低估（会把 token 低估 1.83 倍，导致请求超窗）。

截断优先级（方案第七节第 2 条）：
1. 先丢附件（按附件边界**整块**丢，保留最先出现的若干份）；
2. 再截正文（**从尾部**截断，保留开头与结论）；
3. **系统提示词模板永不裁剪**——裁剪后模型行为不可预期。

截断/丢弃必须返回计数，由调用方写入报告（红线：不静默丢数据）。
"""

from __future__ import annotations

from dataclasses import dataclass, field

CHARS_PER_TOKEN = 0.85

# 附件块在拼接文本里的分隔标记，参照 pipeline 的拼接格式
ATTACH_SEPARATOR = "\n\n=== 附件 "


def count_tokens(text: str) -> int:
    """保守估算 token 数（向上取整，永不低于真实值的一半）。"""
    if not text:
        return 0
    return int(len(text) / CHARS_PER_TOKEN) + 1


def chars_for_tokens(tokens: int) -> int:
    """给定 token 预算，返回可容纳的中文字符数。"""
    if tokens <= 0:
        return 0
    return int(tokens * CHARS_PER_TOKEN)


@dataclass(frozen=True)
class BudgetResult:
    """预算整理结果。``text`` 为可安全发送的正文。"""

    text: str
    original_chars: int = 0
    final_chars: int = 0
    dropped_attachments: int = 0
    truncated_chars: int = 0
    truncated: bool = False
    notes: tuple[str, ...] = field(default=())

    @property
    def estimated_tokens(self) -> int:
        return count_tokens(self.text)


def split_attachment_blocks(text: str) -> tuple[str, list[str]]:
    """把拼接正文拆成 (主文本, 附件块列表)。

    附件块以 ``ATTACH_SEPARATOR`` 开头；没有附件时返回 (text, [])。
    """
    if ATTACH_SEPARATOR not in text:
        return text, []
    head, *rest = text.split(ATTACH_SEPARATOR)
    blocks = ["=== 附件 " + chunk for chunk in rest]
    return head, blocks


def fit_to_budget(
    system_prompt: str,
    body: str,
    context_window: int,
    max_tokens: int,
    reserve_ratio: float = 0.9,
) -> BudgetResult:
    """按优先级把正文压进上下文窗口。

    * 预算 = ``context_window * reserve_ratio``（给对话开销留余量）减去输出 ``max_tokens``；
    * 模板本身超出预算时**不裁剪模板**，只把正文压到最小（仅保留前 200 字提示），
      并在 notes 里说明——这是"宁可发送少量正文也不要破坏提示词"的取舍；
    * 丢弃附件时从尾部整块丢弃，先丢后出现的附件。
    """
    notes: list[str] = []
    limit_tokens = max(int(context_window * reserve_ratio) - max_tokens, 256)
    limit_chars = chars_for_tokens(limit_tokens)

    prompt_tokens = count_tokens(system_prompt)
    if prompt_tokens >= limit_tokens:
        notes.append(
            f"提示词模板本身约 {prompt_tokens} token，已超出可用预算 {limit_tokens} token；"
            "模板未被裁剪，正文仅保留开头 200 字，请缩短提示词或换用更大上下文模型"
        )
        head, blocks = split_attachment_blocks(body)
        kept = head[:200]
        return BudgetResult(
            text=kept,
            original_chars=len(body),
            final_chars=len(kept),
            dropped_attachments=len(blocks),
            truncated_chars=max(len(body) - len(kept), 0),
            truncated=True,
            notes=tuple(notes),
        )

    body_budget = limit_chars - len(system_prompt)

    if len(body) <= body_budget:
        return BudgetResult(
            text=body,
            original_chars=len(body),
            final_chars=len(body),
            notes=tuple(notes),
        )

    head, blocks = split_attachment_blocks(body)
    dropped = 0
    # 1) 整块丢附件（从尾部丢，保留靠前的）
    while blocks and len(head) + len(ATTACH_SEPARATOR.join(blocks)) > body_budget:
        blocks.pop()
        dropped += 1
    if dropped:
        notes.append(f"因超出上下文窗口，已丢弃 {dropped} 个附件文本块（按整块丢弃）")
        body = head + "".join(ATTACH_SEPARATOR + b.removeprefix("=== 附件 ") for b in blocks)

    # 2) 从尾部截正文
    truncated_chars = 0
    if len(body) > body_budget:
        truncated_chars = len(body) - body_budget
        cut = body[:body_budget]
        # 尽量不切断句子：回退到最近的句末标点
        for marker in ("。", "！", "？", "\n", "；"):
            pos = cut.rfind(marker)
            if pos > body_budget * 0.8:
                cut = cut[: pos + 1]
                break
        body = cut
        notes.append(f"正文从尾部截断 {truncated_chars} 字以适配上下文窗口")

    return BudgetResult(
        text=body,
        original_chars=len(body) + truncated_chars,
        final_chars=len(body),
        dropped_attachments=dropped,
        truncated_chars=truncated_chars,
        truncated=bool(dropped or truncated_chars),
        notes=tuple(notes),
    )
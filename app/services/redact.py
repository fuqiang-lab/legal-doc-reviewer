"""脱敏（纯函数，无 DB / 无网络依赖 —— 项目红线）。

规则来自后台可编辑的 Markdown 文档（``app/services/redact_rules.py`` 负责解析）。
本模块只做替换与记录，**不读文件、不发请求、不写库**，方便离线单测。

设计要点：
* 所有规则合成一条交替表达式，按优先级从左到右扫描，**先命中先替换**，
  因此身份证（优先级 10）不会被银行卡规则（50）截断。
* 同一原文串在全文复用同一占位符序号：``[身份证#1]`` 第二次出现仍是 ``#1``。
* 替换记录只保存截断后的原文片段（20 字），不额外扩大敏感信息落点。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.services.redact_rules import RedactRule, RuleParseResult, load_rules, parse_rules

MAX_SNIPPET = 20
MASK_CHAR = "█"


@dataclass(frozen=True)
class RedactionItem:
    """一处脱敏记录。``origin_snippet`` 已截断至 20 字。"""

    kind: str
    placeholder: str
    origin_snippet: str

    def as_dict(self) -> dict[str, str]:
        return {
            "kind": self.kind,
            "placeholder": self.placeholder,
            "origin_snippet": self.origin_snippet,
        }


@dataclass(frozen=True)
class RedactResult:
    text: str
    items: tuple[RedactionItem, ...] = ()
    errors: tuple[str, ...] = ()
    rule_count: int = 0

    @property
    def count(self) -> int:
        """不同实体个数（占位符去重后的数量）。"""
        return len(self.items)

    # 命中次数（含重复出现的同一实体），置于末尾以免影响位置参数顺序
    _hits: int = field(default=0, repr=False)

    @property
    def hit_count(self) -> int:
        """命中次数（含重复出现的同一实体）。"""
        return self._hits


def _mask(snippet: str) -> str:
    return MASK_CHAR * min(len(snippet), 8)


def redact_text(text: str, rules: tuple[RedactRule, ...]) -> RedactResult:
    """用给定规则脱敏。``rules`` 应已按优先级排好序。"""
    if not text or not rules:
        return RedactResult(text=text or "", items=(), errors=(), rule_count=len(rules))

    parts: list[str] = []
    for idx, rule in enumerate(rules):
        parts.append(f"(?P<r{idx}>{rule.pattern})")
    combined = re.compile("|".join(parts))

    index_by_kind: dict[str, int] = {}
    placeholder_by_value: dict[tuple[str, str], str] = {}
    items: list[RedactionItem] = []
    hits = 0
    out: list[str] = []
    cursor = 0

    def replace(match: re.Match[str]) -> str:
        nonlocal hits
        if match.lastgroup is None or not match.group():
            return match.group(0)
        rule = rules[int(match.lastgroup[1:])]
        value = match.group()
        key = (rule.kind, value)
        existing = placeholder_by_value.get(key)
        if existing is not None:
            hits += 1
            return existing
        index_by_kind[rule.kind] = index_by_kind.get(rule.kind, 0) + 1
        placeholder = f"[{rule.kind}#{index_by_kind[rule.kind]}]"
        placeholder_by_value[key] = placeholder
        items.append(
            RedactionItem(
                kind=rule.kind,
                placeholder=placeholder,
                origin_snippet=value[:MAX_SNIPPET],
            )
        )
        hits += 1
        return placeholder

    # 逐段扫描，保证替换结果不会被后续规则二次匹配
    for match in combined.finditer(text):
        out.append(text[cursor : match.start()])
        out.append(replace(match))
        cursor = match.end()
    out.append(text[cursor:])

    return RedactResult(
        text="".join(out),
        items=tuple(items),
        errors=(),
        rule_count=len(rules),
        _hits=hits,
    )


def redact(text: str, document: str | None = None) -> RedactResult:
    """入口：使用当前生效的规则文档脱敏。

    ``document`` 传 Markdown 文本可覆盖文件内容（便于测试与预览）。
    """
    if document is None:
        parsed: RuleParseResult = load_rules()
    else:
        parsed = parse_rules(document)
    result = redact_text(text, parsed.rules)
    return RedactResult(
        text=result.text,
        items=result.items,
        errors=parsed.errors,
        rule_count=result.rule_count,
        _hits=result.hit_count,
    )


def preview(text: str, document: str, limit: int = 50) -> dict[str, object]:
    """后台「预览」用：不落库，直接返回脱敏后的文本与记录。"""
    parsed = parse_rules(document)
    result = redact_text(text, parsed.rules)
    return {
        "text": result.text,
        "items": [i.as_dict() for i in result.items[:limit]],
        "count": result.count,
        "hit_count": result.hit_count,
        "errors": list(parsed.errors),
        "rule_count": result.rule_count,
    }
"""脱敏（纯函数，无 DB / 无网络依赖 —— 项目红线）。

规则来自后台可编辑的 Markdown 文档（``app/services/redact_rules.py`` 负责解析）。
本模块只做替换与记录，**不读文件、不发请求、不写库**，方便离线单测。

设计要点：
* 所有规则合成一条交替表达式，按优先级从左到右扫描，**先命中先替换**，
  因此身份证（优先级 10）不会被银行卡规则（50）截断。
* 两种替换方式：
  - **占位符型（默认）**：``[身份证#1]``，同一原文串全文复用同一序号。
  - **化名型（规则标题第四段写 company / person）**：按拼音首字母生成化名，
    ``华南公司`` → ``HNGS``、``张三`` → ``ZS``；首字母相同的不同名称自动加
    ``_A`` / ``_B`` 区分（``HNGS_A``、``HNGS_B``）。见 ``app.services.pinyin``。
* 替换记录只保存截断后的原文片段（20 字），不额外扩大敏感信息落点。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.services import pinyin
from app.services.redact_rules import (
    ALIAS_COMPANY,
    ALIAS_PERSON,
    RedactRule,
    RuleParseResult,
    load_rules,
    parse_rules,
)

MAX_SNIPPET = 20
MASK_CHAR = "█"
# 理论上不可能重复这么多次；只为防止死循环
_MAX_ALIAS_PROBE = 200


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


def _suffix(index: int) -> str:
    """0 → A，1 → B …… 25 → Z，26 → AA（用尽 26 个字母后继续递增）。"""
    letters = ""
    n = index
    while True:
        letters = chr(ord("A") + n % 26) + letters
        n = n // 26 - 1
        if n < 0:
            return letters


def _compile(rules: tuple[RedactRule, ...]) -> re.Pattern[str]:
    """把所有规则合成一条交替表达式，按给定顺序（已按优先级排好）从左到右匹配。"""
    parts: list[str] = []
    for idx, rule in enumerate(rules):
        parts.append(f"(?P<r{idx}>{rule.pattern})")
    return re.compile("|".join(parts))


class _AliasNamer:
    """同一批规则内为化名规则分配不重复的化名。

    先按 base（首字母串）分组；**首字母相同的不同名称全部加后缀**：
    ``HNGS_A``、``HNGS_B``…；只有一个名称时用 ``HNGS`` 本身，不凭空加 ``_A``。

    公司名正则为了让「北京华夏达建筑工程有限公司」整体命中，会把前面的
    角色词与动词一起吞进来（``被告北京华夏达…``、``诉华南公司``）。
    这里负责把这段前缀切出来、**替换时原样保留**，只把名称本体换成化名。
    """

    def __init__(self, rule: RedactRule) -> None:
        self.rule = rule
        self.bases: dict[str, str] = {}  # 原文 → base
        self.groups: dict[str, list[str]] = {}  # base → [原文, ...]（按首次出现顺序）
        self.assigned: dict[str, str] = {}  # 原文 → 最终化名
        self.prefixes: dict[str, str] = {}  # 原文 → 需要原样保留的前缀

    def split(self, value: str) -> tuple[str, str]:
        """把一次匹配拆成「原样保留的前缀」和「名称本体」。"""
        if self.rule.alias == ALIAS_COMPANY:
            body = pinyin.trim_name_head(value)
            prefix = value[: len(value) - len(body)] if body else value
            return prefix, body
        # 人名：只保留角色词与分隔符，如「原告：」「被告 」
        body = pinyin.last_name_person(value)
        prefix = value[: len(value) - len(body)] if body else value
        return prefix, body

    def _base_of(self, value: str) -> str:
        _prefix, body = self.split(value)
        if self.rule.alias == ALIAS_COMPANY:
            return pinyin.company_code(body)
        return pinyin.person_code(body)

    def register(self, value: str) -> bool:
        """登记一个匹配到的原文片段（首次出现才登记）。"""
        if value in self.bases:
            return False
        self.bases[value] = self._base_of(value)
        self.groups.setdefault(self.bases[value], []).append(value)
        return True

    def finalize(self) -> None:
        """根据分组结果确定每个原文片段的化名。"""
        for base, members in self.groups.items():
            for idx, value in enumerate(members):
                code = base if len(members) == 1 else f"{base}_{_suffix(idx)}"
                self.assigned[value] = code
                prefix, _body = self.split(value)
                self.prefixes[value] = prefix

    def render(self, value: str) -> str:
        """替换文本：前缀原样保留 + 化名。"""
        code = self.assigned.get(value) or self.fallback_code(value)
        prefix = self.prefixes.get(value)
        if prefix is None:
            prefix = self.split(value)[0]
        return f"{prefix}{code}"

    def fallback_code(self, value: str) -> str:
        """未走到 finalize 时的兜底化名（理论上不会用到）。"""
        return self._base_of(value)


def redact_text(text: str, rules: tuple[RedactRule, ...]) -> RedactResult:
    """用给定规则脱敏。``rules`` 应已按优先级排好序。"""
    if not text or not rules:
        return RedactResult(text=text or "", items=(), errors=(), rule_count=len(rules))

    combined = _compile(rules)

    # 化名要先知道「全文有哪些名称、哪些首字母会撞」才能定编号，而名称只能靠
    # 扫描找出来 —— 因此先做一轮预扫描，只登记名称，**不改文本**。
    #
    # 为什么不能先替换再扫：化名（HNGS）是纯字母串，先落地就会被车牌、邮箱等
    # 后续规则二次命中，所以正文只扫一次，化名在扫描时直接产出。
    alias_names: dict[int, _AliasNamer] = {
        idx: _AliasNamer(rule) for idx, rule in enumerate(rules) if rule.alias
    }
    if alias_names:
        for match in combined.finditer(text):
            if match.lastgroup is None or not match.group():
                continue
            namer = alias_names.get(int(match.lastgroup[1:]))
            if namer is not None:
                namer.register(match.group())
        for namer in alias_names.values():
            namer.finalize()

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
        rule_idx = int(match.lastgroup[1:])
        rule = rules[rule_idx]
        value = match.group()

        namer = alias_names.get(rule_idx)
        if namer is not None:
            # 化名型：前缀（角色词/动词）原样保留，只有名称本体换成化名。
            # origin_snippet 只记化名、不留原文——否则人名/公司名会以「片段」形式
            # 落进数据库和页面，与「原文用完即弃」的红线冲突。
            rendered = namer.render(value)
            code = namer.assigned.get(value) or namer.fallback_code(value)
            key = (rule.kind, value)
            if key not in placeholder_by_value:
                placeholder_by_value[key] = code
                items.append(
                    RedactionItem(
                        kind=rule.kind,
                        placeholder=code,
                        origin_snippet=code,
                    )
                )
            hits += 1
            return rendered

        # 占位符型：同一原文串全文复用同一序号
        existing = placeholder_by_value.get((rule.kind, value))
        if existing is not None:
            hits += 1
            return existing
        index_by_kind[rule.kind] = index_by_kind.get(rule.kind, 0) + 1
        placeholder = f"[{rule.kind}#{index_by_kind[rule.kind]}]"
        placeholder_by_value[(rule.kind, value)] = placeholder
        items.append(
            RedactionItem(
                kind=rule.kind,
                placeholder=placeholder,
                origin_snippet=value[:MAX_SNIPPET],
            )
        )
        hits += 1
        return placeholder

    # 逐段扫描：匹配到的片段才替换，未匹配的原文原样保留，
    # 因此化名不会被后续规则二次匹配，也不会与原文其它内容混在一起。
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
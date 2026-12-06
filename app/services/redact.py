"""脱敏（纯函数，无 DB / 无网络依赖 —— 项目红线）。

规则来自后台可编辑的 Markdown 文档（``app/services/redact_rules.py`` 负责解析）。
本模块只做替换与记录，**不读文件、不发请求、不写库**，方便离线单测。

设计要点：
* 所有规则合成一条交替表达式，按优先级从左到右扫描，**先命中先替换**，
  因此身份证（优先级 10）不会被银行卡规则（50）截断。
* 两种替换方式：
  - **占位符型（默认）**：``[身份证#1]``，同一原文串全文复用同一序号。
  - **化名型（规则标题第四段）**：
    - ``company`` / ``person``：按拼音首字母生成化名，``华南公司`` → ``HNGS``、
      ``张三`` → ``ZS``；首字母相同的不同名称自动加 ``_A`` / ``_B`` 区分。
      见 ``app.services.pinyin``。
    - ``xxx``：地名、项目名称、当事人本体一律替换为 ``XXX``（不保留首字母）。
* 规则标题第五段给出「上下文标签」（如 ``甲方,乙方``）时，标签原样保留，
  只替换名称本体：``甲方：天津某公司`` → ``甲方：XXX``。
* 替换记录只保存截断后的原文片段（20 字），不额外扩大敏感信息落点。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from app.services import pinyin
from app.services.redact_rules import (
    ALIAS_COMPANY,
    ALIAS_PERSON,
    ALIAS_XXX,
    RedactRule,
    RuleParseResult,
    load_rules,
    parse_rules,
)

MAX_SNIPPET = 20
MASK_CHAR = "█"
# 半静态信息（地名、项目名、当事人）统一替换成的字符串。
# 为什么固定写 XXX 而不是拼音首字母：地名首字母（小营盘 → XYP）本身就是可识别信息。
XXX_TOKEN = "XXX"
# 标签与名称之间可能出现的分隔符（「甲方：」「乙　方（章）：」「工程名称:」）
_LABEL_SEPARATORS = " \t\u3000:：、（(）)【】[]#·-—"
# 正则按词边界整段捕获时顺带吞进的停顿符/标点，替换时必须原样留在正文里。
_NAME_STOPFIX = " \t\u3000，,。；;、：:！!？?（）()《》<>\"'“”‘’…—·"
# 名称前面可以原样保留的角色词/虚词。正则从左到右扫描时，为了让 `{2,3}?` 凑够字数，
# 会把「被告」「按」这类词一起吞进匹配；这里把它们切出来、替换时原样留在正文里，
# 避免出现「被XXX」「XXX工程建设标准」这种读不通的句子。按长度从长到短匹配。
ALIAS_KEEP_PREFIXES: tuple[str, ...] = (
    "委托代理人",
    "法定代表人",
    "申请执行人",
    "被执行人",
    "被上诉人",
    "被申请人",
    "第三人",
    "上诉人",
    "申请人",
    "被告人",
    "原告",
    "被告",
    "证人",
    "负责人",
    "当事人",
    "代理人",
    "甲方",
    "乙方",
    "诉",
    "按",
    "在",
    "由",
    "赴",
    "驻",
    "至",
    "经",
    "向",
    "自",
    "于",
    "和",
    "与",
    "及",
    "对",
    "的",
)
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
    """为同一条规则内的化名分配不重复的化名。

    先按 base（首字母串）分组；**首字母相同的不同名称全部加后缀**：
    ``HNGS_A``、``HNGS_B``…；只有一个名称时用 ``HNGS`` 本身，不凭空加 ``_A``。

    去重与编号都以「名称本体」为准，**不是整段匹配串**：正则会把角色词一起命中
    （``原告张三`` / ``被告张三``），若按整段比较，同一个人就会拿到两个化名
    （``ZS_A`` / ``ZS_B``），模型据此会当成两个当事人。角色词只是前缀，
    替换时原样留在正文里。

    ``alias == xxx`` 的规则（地名、项目名称、当事人）不做首字母化名，
    名称本体一律替换成 ``XXX``；不同实体共用同一个 ``XXX`` 是刻意的——
    地名/项目名的首字母本身就足以定位到原实体，保留区分反而泄漏信息。

    公司名正则为了让「北京华夏达建筑工程有限公司」整体命中，会把前面的
    角色词与动词一起吞进来（``被告北京华夏达…``、``诉华南公司``）。
    这里负责把这段前缀切出来、**替换时原样保留**，只把名称本体换成化名。
    """

    def __init__(self, rule: RedactRule) -> None:
        self.rule = rule
        self.bases: dict[str, str] = {}  # 名称本体 → base
        self.groups: dict[str, list[str]] = {}  # base → [名称本体, ...]（按首次出现顺序）
        self.assigned: dict[str, str] = {}  # 名称本体 → 最终化名

    def split(self, value: str) -> tuple[str, str, str]:
        """把一次匹配拆成「原样保留的前缀/标签」「名称本体」「原样保留的后缀」。

        第三段（后缀）对 ``xxx`` 型与 ``person`` 型都有意义：
        前者是地名/工程名正则按词边界整段捕获时吞进的「。」「，」；
        后者是姓名被多吞进来的动词（``原告张三起`` → 后缀「起」）。
        不把它留下，就会出现「驻XXX。」「原告ZS诉」式残句。
        """
        if self.rule.alias == ALIAS_XXX:
            return self._split_label(value)
        if self.rule.alias == ALIAS_COMPANY:
            body = pinyin.trim_name_head(value)
            prefix = value[: len(value) - len(body)] if body else value
            return prefix, body, ""
        # 人名：只保留角色词与分隔符，如「原告：」「被告 」；
        # 姓名本体再剥掉尾部被吞进来的动词，剥掉的字符原样作为后缀留在正文里。
        raw_body = pinyin.last_name_person(value)
        body = pinyin.trim_name_tail(raw_body)
        if not body:
            return value, "", ""
        prefix = value[: len(value) - len(raw_body)]
        tail = raw_body[len(body) :] if raw_body.startswith(body) else ""
        return prefix, body, tail

    def _split_label(self, value: str) -> tuple[str, str, str]:
        """按第五段标签切前缀：``甲方：天津某公司`` → ``("甲方：", "天津某公司", "")``。

        标签按长度从长到短匹配，标签与名称之间的冒号/空格/括号算进前缀，
        这样「甲方（章）：」「工程名称：」「工程地点：」都能原样保留。
        没有标签时，只剥掉首尾的停顿符/标点。
        """
        raw = value or ""
        text = raw.lstrip()
        lead = raw[: len(raw) - len(text)]

        def finish(head: str, rest: str) -> tuple[str, str, str]:
            body = rest.strip(_NAME_STOPFIX)
            if not body:
                return lead + head + rest, "", ""
            start = rest.index(body)
            end = start + len(body)
            return lead + head + rest[:start], body, rest[end:]

        for label in self.rule.labels:
            if not text.startswith(label):
                continue
            rest = text[len(label) :]
            # 标签后面的分隔符（：、空格、（章））原样保留
            body = rest.strip(_NAME_STOPFIX)
            if not body:
                return lead + text, "", ""
            start = rest.index(body)
            return lead + text[: len(label)] + rest[:start], body, rest[start + len(body) :]

        # 没有配置标签的规则（地名/公司名）：公司名正则会把「被告」「诉」这类角色词吞进匹配，
        # 必须切出来原样保留。候选前缀按长度从长到短，只把**整个**角色词/动词留在前面。
        for prefix in ALIAS_KEEP_PREFIXES:
            if text.startswith(prefix) and len(text) > len(prefix):
                rest = text[len(prefix) :]
                body = rest.strip(_NAME_STOPFIX)
                if not body:
                    continue
                start = rest.index(body)
                return lead + prefix + rest[:start], body, rest[start + len(body) :]
        return finish("", text)

    def body_of(self, value: str) -> str:
        """整段匹配串 → 名称本体（去掉原样保留的角色词/标签/标点）。"""
        return self.split(value)[1]

    def _base_of(self, body: str) -> str:
        if self.rule.alias == ALIAS_XXX:
            return XXX_TOKEN
        if self.rule.alias == ALIAS_COMPANY:
            return pinyin.company_code(body)
        return pinyin.person_code(body)

    def register(self, value: str) -> bool:
        """登记一个匹配到的片段（同一名称本体只登记一次）。"""
        body = self.body_of(value)
        if not body or body in self.bases:
            return False
        self.bases[body] = self._base_of(body)
        self.groups.setdefault(self.bases[body], []).append(body)
        return True

    def finalize(self) -> None:
        """根据分组结果确定每个名称本体的化名。

        ``xxx`` 型不分组去重——所有名称本体共用 ``XXX``，任何 ``_A/_B`` 后缀
        都会重新引入「这是第几个不同实体」的可识别信息。
        """
        if self.rule.alias == ALIAS_XXX:
            for body in self.bases:
                self.assigned[body] = XXX_TOKEN
            return
        for base, members in self.groups.items():
            for idx, body in enumerate(members):
                self.assigned[body] = base if len(members) == 1 else f"{base}_{_suffix(idx)}"

    def alias_of(self, value: str) -> str:
        """整段匹配串对应的化名（前缀不参与查表）。"""
        body = self.body_of(value)
        return self.assigned.get(body) or self.fallback_code(body)

    def render(self, value: str) -> str:
        """替换文本：前缀（角色词/标签）原样保留 + 化名 + 后缀原样保留。"""
        prefix, _body, tail = self.split(value)
        return f"{prefix}{self.alias_of(value)}{tail}"

    def fallback_code(self, body: str) -> str:
        """未走到 finalize 时的兜底化名（理论上不会用到）。"""
        return self._base_of(body)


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
            code = namer.alias_of(value)
            # xxx 型没有去重概念（全部同名），记录按命中逐条留痕，报告里才能看出
            # 「这份材料脱了几处地名」；company/person 按**名称本体**去重——
            # 「原告张三」与「被告张三」是同一个人，不该记成两条。
            key: tuple = (rule.kind, namer.body_of(value) or value)
            if rule.alias == ALIAS_XXX:
                key = (rule.kind, value, match.start())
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
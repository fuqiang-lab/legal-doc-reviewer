"""脱敏规则文档解析与文件管理（无 DB、无网络依赖）。

规则文档是 Markdown（``data/redaction_rules.md``），由后台人工编辑。格式见文件内的「编辑说明」：

    ## 规则名称 | 占位符类型 | 优先级 | 化名方式 | 上下文标签
    ```regex
    正则表达式
    ```
    说明文字

后两段可选：第四段「化名方式」决定替换形态，第五段「上下文标签」列出必须原样保留的前缀
（如「甲方：」）。本模块只做「解析 / 校验 / 读 / 写」，不碰数据库与网络，可离线单测。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path

from app.services.default_redaction_rules import RULES_MD

HEADING_RE = re.compile(r"^##\s+(?P<body>.+?)\s*$")
# 代码块围栏：``` 或 ~~~，允许更长的围栏（用于在示例里嵌套短围栏）
FENCE_RE = re.compile(r"^(?P<fence>`{3,}|~{3,})\s*(?P<lang>[\w-]*)\s*$")
INTRO_MARKER = "## 规则列表"
MAX_RULES = 200

# 规则标题必须写成「名称 | 类型 | 优先级」三段，可选第四段「化名方式」、
# 可选第五段「上下文标签」；不满足的二级标题（如「## 编辑说明」）视为普通说明段落，
# 不报错也不跳过告警。
RULE_HEADING_RE = re.compile(r"^##\s+[^|]+?\|[^|]+?\|[^|]+?(?:\|[^|]*?){0,2}\s*$")
# 语法示例所在的代码块语言标记，解析时整体忽略
EXAMPLE_LANGS = {"", "text", "plain", "plaintext", "markdown", "md"}

# 化名型规则类型：名称 → 拼音首字母（公司名去法定后缀、人名保留全名首字母），
# 或统一替换为 ``XXX``（地名、项目名称等没有可靠拼音区分度的实体）。
# 值会写进规则标题的第四段：``## 公司名称 | 公司 | 25 | company``。
ALIAS_COMPANY = "company"
ALIAS_PERSON = "person"
# 「小营盘」的拼音首字母是 XYP —— 保留首字母等于把地名泄露出去，因此地名/项目名一律 XXX。
ALIAS_XXX = "xxx"
ALIAS_STYLES: dict[str, str] = {
    ALIAS_COMPANY: "公司：去掉组织形式后缀后取拼音首字母（华南公司 → HNGS）",
    ALIAS_PERSON: "人名：取全名拼音首字母（张三 → ZS）",
    ALIAS_XXX: "统一替换为 XXX（地名、项目名称、当事人名称）",
}

# 第五段「上下文标签」：匹配串开头的标签原样保留，只替换名称本体。
# 例：``(甲方|乙方)[：:]…`` 配标签 ``甲方,乙方``，则「甲方：天津某公司」→「甲方：XXX」，
# 而不是把「甲方」也一起算进化名（早期自定义 ID 形如 TJSJNQSFCQGS 就是这么来的）。
DEFAULT_CONTEXT_LABEL = "标签"
MAX_LABELS = 40
MAX_LABEL_LEN = 12


def parse_context_labels(text: str) -> tuple[str, ...]:
    """解析标题第五段：``甲方,乙方`` → ``("甲方", "乙方")``。

    中英文逗号都当分隔符；空串表示「没有标签」；单个标签超过 12 字视为写错。
    """
    raw = (text or "").replace("，", ",").strip()
    labels: list[str] = []
    for part in raw.split(","):
        label = part.strip()
        if not label:
            continue
        if len(label) > MAX_LABEL_LEN or len(labels) >= MAX_LABELS:
            continue
        labels.append(label)
    # 长标签优先，避免「甲方」吃掉本该由「原甲方」命中的前缀
    return tuple(sorted(set(labels), key=lambda s: (-len(s), s)))


@dataclass(frozen=True)
class RedactRule:
    """一条可执行规则。``priority`` 越小越先匹配。"""

    name: str
    kind: str
    pattern: str
    flags: int = 0
    priority: int = 100
    note: str = ""
    line: int = 0
    # 化名型规则：命中的原文按「拼音首字母」生成化名（华南公司 → HNGS），
    # 而不是 ``[类型#序号]`` 占位符。取值见 ALIAS_STYLES。
    alias: str = ""
    # 规则标题第五段：匹配串开头必须原样保留的上下文标签（如「甲方：」）。
    labels: tuple[str, ...] = ()
    compiled: re.Pattern[str] = field(default=None, repr=False, compare=False)  # type: ignore[assignment]


@dataclass(frozen=True)
class RuleParseResult:
    """解析结果。``errors`` 中的问题不会中断脱敏，只是该条规则被跳过。"""

    rules: tuple[RedactRule, ...]
    errors: tuple[str, ...]


def _parse_header(body: str) -> tuple[str, str, str, str, str]:
    parts = [p.strip() for p in body.split("|")]
    while len(parts) < 5:
        parts.append("")
    return parts[0], parts[1], parts[2], parts[3], parts[4]


def parse_rules(markdown: str) -> RuleParseResult:
    """把规则文档解析成可执行规则列表。解析失败的单条规则进入 errors。

    只有形如 ``## 名称 | 类型 | 优先级`` 的标题才被当作规则；其他二级标题
    （「编辑说明」「硬性约束」等）按普通说明段落忽略。语法示例代码块（```text）整体跳过。
    """
    rules: list[RedactRule] = []
    errors: list[str] = []
    lines = markdown.splitlines()

    i = 0
    seen_kinds: dict[str, str] = {}
    while i < len(lines):
        line = lines[i]

        # 代码块：只有「规则标题之后紧跟的 regex 代码块」才是规则，
        # 其余代码块（语法示例、说明文字里的围栏）整体跳过，含其内部行
        fence = FENCE_RE.match(line)
        if fence:
            marker = fence.group("fence")
            i += 1
            while i < len(lines) and not lines[i].strip().startswith(marker):
                i += 1
            i += 1
            continue

        if not RULE_HEADING_RE.match(line):
            i += 1
            continue

        name, kind, prio_txt, alias_txt, label_txt = _parse_header(
            HEADING_RE.match(line).group("body")
        )
        head_line = i + 1
        i += 1

        # 找本标题下的第一个 regex 代码块
        pattern: str | None = None
        note_lines: list[str] = []
        while i < len(lines) and not lines[i].strip():
            i += 1
        if i < len(lines) and FENCE_RE.match(lines[i]):
            outer = FENCE_RE.match(lines[i])
            assert outer is not None
            lang = outer.group("lang").lower()
            marker = outer.group("fence")
            if lang not in {"regex", "re", "regexp"}:
                errors.append(
                    f"第 {i + 1} 行：规则「{name}」的代码块语言标记为 {lang!r}，应为 regex，规则跳过"
                )
                i += 1
            else:
                i += 1
                buf: list[str] = []
                closed = False
                while i < len(lines):
                    if lines[i].strip().startswith(marker):
                        closed = True
                        i += 1
                        break
                    buf.append(lines[i])
                    i += 1
                pattern = "\n".join(buf).strip()
                if not closed:
                    errors.append(f"第 {head_line} 行：规则「{name}」代码块未闭合，规则跳过")

        # 收集说明文字，直到下一个标题
        while i < len(lines) and not HEADING_RE.match(lines[i]):
            if lines[i].strip():
                note_lines.append(lines[i].strip())
            i += 1

        if not name:
            errors.append(f"第 {head_line} 行：缺少规则名称，跳过")
            continue
        if not kind:
            errors.append(f"第 {head_line} 行：规则「{name}」缺少占位符类型，跳过")
            continue
        if pattern is None:
            errors.append(f"第 {head_line} 行：规则「{name}」没有 regex 代码块，跳过")
            continue
        if not pattern:
            errors.append(f"第 {head_line} 行：规则「{name}」正则为空，跳过")
            continue

        try:
            priority = int(prio_txt)
        except ValueError:
            errors.append(f"第 {head_line} 行：规则「{name}」优先级 {prio_txt!r} 不是整数，跳过")
            continue

        # 第四段是可选的「化名方式」；写错只降级为占位符规则并告警，不整条丢弃
        alias = alias_txt.lower()
        if alias and alias not in ALIAS_STYLES:
            errors.append(
                f"第 {head_line} 行：规则「{name}」的化名方式 {alias_txt!r} 不可识别"
                f"（可选 {' / '.join(ALIAS_STYLES)}），已按普通占位符规则处理"
            )
            alias = ""

        try:
            compiled = re.compile(pattern)
        except re.error as exc:
            errors.append(f"第 {head_line} 行：规则「{name}」正则语法错误（{exc}），跳过")
            continue

        prev = seen_kinds.get(kind)
        # xxx 型规则共用同一个占位符「XXX」，多条规则共用一个类型是刻意的
        # （地名拆成省级/市级/区县级三条，报告里都归到「地名」下），不提示重名。
        if prev is not None and alias != ALIAS_XXX:
            errors.append(f"第 {head_line} 行：占位符类型「{kind}」与规则「{prev}」重名，仍会生效但占位符序号共用")
        else:
            seen_kinds.setdefault(kind, name)

        if len(rules) >= MAX_RULES:
            errors.append(f"第 {head_line} 行：规则数量超过 {MAX_RULES} 条上限，余下规则忽略")
            break

        rules.append(
            RedactRule(
                name=name,
                kind=kind,
                pattern=pattern,
                priority=priority,
                alias=alias,
                labels=parse_context_labels(label_txt),
                note=" ".join(note_lines)[:300],
                line=head_line,
                compiled=compiled,
            )
        )

    if not rules:
        errors.append("没有任何有效规则：脱敏将不替换任何内容，请检查规则文档格式")

    rules.sort(key=lambda r: (r.priority, r.line))
    return RuleParseResult(rules=tuple(rules), errors=tuple(errors))


# --------------------------------------------------------------------------- #
# 规则文件管理
# --------------------------------------------------------------------------- #
def rules_path() -> Path:
    """规则文件位置（跟随 LDR_DATA_DIR，见 app.settings.data_dir）。"""
    from app.settings import data_dir

    return data_dir() / "redaction_rules.md"


def ensure_rules_file() -> Path:
    """规则文件不存在时用内置默认规则生成；返回路径。"""
    from app.settings import ensure_dirs

    ensure_dirs()
    path = rules_path()
    if not path.exists():
        path.write_text(RULES_MD, encoding="utf-8")
    return path


def load_rules_document() -> str:
    ensure_rules_file()
    return rules_path().read_text(encoding="utf-8")


def save_rules_document(text: str) -> RuleParseResult:
    """保存规则文档。**保存前先解析**：一条有效规则都没有时拒绝写入，避免把脱敏机制写死。"""
    result = parse_rules(text)
    if not result.rules:
        detail = "；".join(result.errors[:5]) or "文档中没有可解析的规则"
        raise ValueError(f"拒绝保存：规则文档解析不出任何有效规则。{detail}")
    ensure_rules_file()
    rules_path().write_text(text, encoding="utf-8")
    return result


def load_rules() -> RuleParseResult:
    return parse_rules(load_rules_document())

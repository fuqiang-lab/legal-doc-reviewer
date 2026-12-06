"""姓名 / 单位名称 → 拼音首字母化名（纯函数，无 DB、无网络依赖）。

用途：脱敏时把「华南公司」替换为 ``HNGS``、「张三」替换为 ``ZS``，
既去掉可识别信息，又保留名称的结构与角色线索（见 README 三、脱敏）。

设计要点：
* 只使用标准库 + ``pypinyin``（轻量纯 Python 包），不做任何 IO，可直接单测。
* 公司名先**去掉法定组织形式后缀**再取首字母：``华南建筑工程有限公司`` → ``HNJZGC``；
  否则「有限公司」四个字会污染每一个单位名的尾字母，结果既长又无区分度。
* 首字母相同的名称由调用方（``app.services.redact``）统一加 ``_A``/``_B`` 后缀区分，
  本模块只负责「一个名称 → 一个首字母串」，不维护任何全局状态。
"""

from __future__ import annotations

import re

# 组织形式后缀：从最长的开始匹配，保证「股份有限公司」不会被「有限公司」截断。
# 注意：「公司」二字**不在**剥离列表里——按约定「华南公司」要得到 HNGS，
# 末端的「公司」本身要参与取首字母；这里剥离的是更长的组织形式词，
# 避免「华南建筑工程有限公司」被算成 HNJZGCYXGS。
COMPANY_SUFFIXES: tuple[str, ...] = (
    "集团股份有限公司",
    "集团有限责任公司",
    "集团有限公司",
    "股份有限公司",
    "有限责任公司",
    "有限公司",
    "分公司",
    "支公司",
    "子公司",
    "总公司",
    "集团",
    "控股",
)

# 常见诉讼角色前缀，不参与化名（「原告华南公司」的化名不该带「YG」）。
# **必须覆盖规则文档里「人名」规则的角色词**（原告、被告、第三人、申请人、被申请人、
# 上诉人、被上诉人、委托代理人、代理人、法定代表人、负责人、证人、当事人），
# 否则角色词会被算进姓名本体（「证人李四」→ ZRLS）。tests/test_redact.py
# 里有一条一致性测试盯着这张表与规则文档，加规则时同步改这里。
ROLE_PREFIXES: tuple[str, ...] = (
    # 长的在前：「委托代理人」必须先于「代理人」匹配，否则会剩下「委托」二字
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
    "起诉人",
    "答辩人",
    "代理人",
    "负责人",
    "当事人",
    "原告",
    "被告",
    "证人",
)

_HAN_RE = re.compile(r"[\u4e00-\u9fa5]")
# 全角/半角括号里的说明性后缀，如「（北京）」「(中国)」
_BRACKET_RE = re.compile(r"[（(][^）)]*[）)]")

# 无法转拼音的字符（英文/数字/生僻符号）直接丢弃，避免出现 "HNGS123" 这类化名
_INVALID_RE = re.compile(r"[^A-Z]")


def _style():
    from pypinyin import Style

    return Style.FIRST_LETTER


def initials(text: str) -> str:
    """汉字串 → 大写拼音首字母串；非汉字字符被丢弃。

    >>> initials("华南")
    'HN'
    >>> initials("张三")
    'ZS'
    """
    if not text:
        return ""
    from pypinyin import lazy_pinyin

    letters = lazy_pinyin(text, style=_style(), errors="ignore")
    return _INVALID_RE.sub("", "".join(part.upper() for part in letters))


def strip_company_suffix(name: str) -> str:
    """去掉单位名称末尾的法定组织形式后缀与括号说明，返回参与取首字母的名称主体。

    规则：剥掉「有限公司 / 股份有限公司 / 集团 …」这类组织形式词，但**保留**
    末端的「公司」「集团」二字对首字母的贡献——约定「华南公司」→ ``HNGS``、
    「华能集团有限公司」→ ``HNJT``。

    >>> strip_company_suffix("华南公司")
    '华南公司'
    >>> strip_company_suffix("华南建筑工程有限公司")
    '华南建筑工程公司'
    >>> strip_company_suffix("华能集团有限公司")
    '华能集团公司'
    """
    if not name:
        return ""
    body = _BRACKET_RE.sub("", name).strip()
    for suffix in COMPANY_SUFFIXES:
        if body.endswith(suffix) and len(body) > len(suffix):
            # 「集团」既是组织形式也是名称的一部分，剥离后补回其首字母
            tail = "集团" if "集团" in suffix else "公司"
            body = body[: -len(suffix)] + tail
            break
    return body.strip()


def strip_role_prefix(name: str) -> str:
    """去掉「原告/被告」等角色前缀与冒号。

    >>> strip_role_prefix("原告：张三")
    '张三'
    """
    body = (name or "").strip().lstrip("：: ").strip()
    for prefix in ROLE_PREFIXES:
        if body.startswith(prefix):
            body = body[len(prefix) :].lstrip("：: ").strip()
            break
    return body


# 名字后面紧跟的动词/虚词。正则为了让姓名凑够字数会把它们一起吞进姓名
# （「原告张三起诉」→ 姓名被捕获成「张三起」），这些字不可能落在姓名末尾，
# 收尾时按字剥掉。只剥到剩 2 字为止——2 字是最短的中文姓名，
# 再往下剥就会把「欧阳」这类复姓拆坏。
NAME_TRAIL_STOPS: tuple[str, ...] = (
    "诉",
    "与",
    "及",
    "和",
    "对",
    "向",
    "系",
    "为",
    "起",
    "未",
    "已",
    "拒",
    "等",
    "到",
    "出",
    "签",
    "陈",
    "答",
    "持",
    "负",
    "应",
    "须",
    "需",
    "在",
    "将",
    "从",
    "由",
    "于",
    "称",
)


def trim_name_tail(name: str) -> str:
    """剥掉姓名末尾被正则吞进来的动词/虚词。

    >>> trim_name_tail("张三起")
    '张三'
    >>> trim_name_tail("王五签")
    '王五'
    >>> trim_name_tail("欧阳娜娜")
    '欧阳娜娜'
    """
    body = name or ""
    while len(body) > 2 and body[-1] in NAME_TRAIL_STOPS:
        body = body[:-1]
    return body


def company_code(name: str) -> str:
    """单位名称 → 首字母化名（不含重名后缀）。

    >>> company_code("华南公司")
    'HNGS'
    >>> company_code("华南建筑工程有限公司")
    'HNJZGC'
    """
    return initials(strip_company_suffix(name))


def person_code(name: str) -> str:
    """人名 → 首字母化名（不含重名后缀）。

    >>> person_code("张三")
    'ZS'
    """
    return initials(name)


# 公司名正则按「词首到组织形式后缀」整段捕获，会把前面的角色词和动词一起吞进来
# （「被告北京华夏达…有限公司」「诉华南公司」）。这些词是段落里的停顿点，
# 从最后一个停顿点之后才开始算名称主体。
NAME_STOP_WORDS: tuple[str, ...] = (
    "诉",
    "与",
    "及",
    "和",
    "对",
    "向",
    "为",
    "系",
    "是",
    "将",
    "其",
    "的",
    "在",
    "由",
    "于",
    "被",
    "所",
    "等",
    "拒不",
    "根据",
    "依据",
    "依照",
    "关于",
    "称",
    "即",
)


def trim_name_head(head: str) -> str:
    """把公司名正则吞进来的前导角色词/动词去掉，返回名称本体。

    >>> trim_name_head("被告北京华夏达建筑有限公司")
    '北京华夏达建筑有限公司'
    >>> trim_name_head("诉华南公司")
    '华南公司'
    """
    body = strip_role_prefix(head)
    cut = 0
    for word in NAME_STOP_WORDS:
        idx = body.rfind(word)
        if idx >= 0 and idx + len(word) > cut:
            cut = idx + len(word)
    body = body[cut:].strip()
    return body or strip_role_prefix(head)


def last_name_person(matched: str) -> str:
    """从「角色词 + 姓名」的整段匹配里取出姓名部分（**不含**尾部去动词）。

    规则会连角色词一起命中（``原告：张三``），化名只需要姓名本体。
    正则还会为了让姓名凑够字数吞掉后面的动词（``原告张三起`` → ``张三起``），
    那是 :func:`trim_name_tail` 的事——这里刻意只剥角色词，
    让调用方（``redact._AliasNamer.split``）能把被剥掉的动词原样留在正文里。

    >>> last_name_person("原告：张三")
    '张三'
    >>> last_name_person("被告李四")
    '李四'
    """
    return strip_role_prefix(matched)


def has_han(text: str) -> bool:
    """是否含汉字（用于判定「这是不是一个中文名」）。"""
    return bool(_HAN_RE.search(text or ""))


def dedupe_key(code: str) -> str:
    """去重比较用的键：大小写无关。"""
    return (code or "").upper()
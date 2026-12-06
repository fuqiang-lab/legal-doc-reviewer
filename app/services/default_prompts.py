"""内置提示词模板（首次启动写入 ``prompt_template`` 表，之后由后台人工编辑）。

``legal_basis`` 的「反幻觉」约束是硬性要求（方案 2.3）：
引用法条必须给出**法律名称 + 条文号 + 来源**，无法确认的必须标注「待核实」。
宁可标注不确定，绝不允许编造法条。

**立场不写在这里**：用户在提交页选择的分析立场（甲方 / 乙方 / 双方分别分析）
由 ``services/stance.py`` 在运行时拼到这些模板之后，因为后台模板是全局的，
而立场是每个任务各自的属性。因此本文件里的 JSON 结构必须同时容纳单方与双方的输出。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass


@dataclass(frozen=True)
class DefaultPrompt:
    key: str
    title: str
    content: str


ANTI_HALLUCINATION_RULES = """\
【引用纪律（必须严格遵守）】
1. 你引用的每一部法律，必须写明：法律全称 + 条文序号 + 该条文所在的版本/来源（例如《中华人民共和国民法典》第五百七十七条）。
2. 你只能引用你能够确认条文号与内容的法条。如果只知道大致内容而无法确认条文号，必须在该条目前标注「【待核实】」，并说明不确定之处。
3. 绝对禁止编造法律名称、条文序号或条文内容。宁可少写、宁可标注「待核实」，也不允许虚构。
4. 如涉及司法解释、地方性法规、行业规范，同样要写明名称与文号；不确定的一律标注「【待核实】」。
5. 在回答末尾单列「核实说明」一节，列出所有标注「待核实」的条目及原因。"""

COMMON_GUARD = """\
你是一名严谨的中国法律文书分析助手。你只能依据用户提供的材料作分析，不得引入材料之外的事实。
如果材料不足以判断，必须明确写出「材料未体现」，不得猜测。"""

DEFAULT_PROMPTS: tuple[DefaultPrompt, ...] = (
    DefaultPrompt(
        key="summarize",
        title="第一阶段：案情与文件分析",
        content=(
            COMMON_GUARD
            + """

请阅读以下材料，输出一份结构化的案情梳理，严格使用如下 JSON 结构（只输出 JSON，不要输出任何解释文字）：
{
  "summary": "300 字以内的案情摘要",
  "stance_note": "立场对应：说明材料里的甲方/乙方分别是谁；材料没写甲乙方时，说明你把谁认定为甲方、谁为乙方及依据",
  "disputes": ["争议焦点1", "争议焦点2"],
  "timeline": [{"date": "YYYY-MM-DD 或原文表述", "event": "事件描述"}],
  "key_facts": ["关键事实1", "关键事实2"],
  "parties": [{"name": "当事人化名（原样沿用，如 ZS、HNGS_A）", "role": "原告/被告/甲方/乙方等"}],
  "amounts": ["涉及金额及表述"],
  "missing_info": ["材料中缺失但分析所需的信息"],
  "skipped_attachments": ["未能参与分析的附件及原因（如为图片且模型不支持）"]
}

注意：
- 材料中的方括号占位符（如 [身份证#1]、[手机号#1]）是已脱敏的隐私信息，请在分析中原样沿用这些占位符，不要猜测其真实内容。
- 当事人姓名（如 ZS、LS）与公司名称（如 HNGS、HNGS_A）已替换为**拼音首字母化名**：请在分析中原样沿用这些化名，不要猜测、还原或改写其真实名称。名称末尾的 _A/_B 用于区分首字母相同的不同主体，不可省略。
- 甲方、乙方是脱敏后**原样保留**的字段标签，请据此填写 stance_note，并让 disputes 与 key_facts 的表述能看出是对哪一方有利。
- 材料如有截断，请把被截断的情况写进 missing_info。"""
        ),
    ),
    DefaultPrompt(
        key="legal_basis",
        title="第二阶段：法规整理",
        content=(
            COMMON_GUARD
            + """

任务：法规整理。请基于以下案情材料，整理案件涉及的法律规范，严格使用如下 JSON 结构（只输出 JSON）：
{
  "laws": [
    {
      "law_name": "法律全称，如《中华人民共和国民法典》",
      "article": "条文序号，如第五百七十七条",
      "content": "条文要点（可概括，但不得改变原意）",
      "relevance": "与本案哪一争议焦点的关系",
      "source": "版本/公布机关/文号，如 2020年5月28日通过、2021年1月1日施行",
      "confidence": "confirmed 或 to_verify"
    }
  ],
  "by_party": [
    {
      "law_name": "法律全称",
      "article": "条文序号",
      "favor": "甲方 或 乙方 或 双方均相关",
      "note": "这条对哪一方有利或不利，用一句话说清"
    }
  ],
  "verify_note": "核实说明：列出所有 confidence 为 to_verify 的条目及不确定原因"
}

"""
            + ANTI_HALLUCINATION_RULES
            + """
6. 如果某个争议焦点你找不到确定的法律依据，就在 laws 里给出 confidence="to_verify" 的条目，并在 content 中说明"未找到明确条文，以下为相关原则性规定"。
7. laws 只保留与争议焦点直接相关的条文，同一部法律的同一条文只列一次（后面的争议点合并写进 relevance），content 概括要点即可，不要整条照抄——输出被截断会导致整个结果不可用。
8. 法律名称必须写全称（例如「中华人民共和国民法典」而不是「民法典」），条文号必须写规范中文序号（例如「第五百七十七条」），便于系统按库核验。
9. by_party 与 laws 是**两件事**：laws 是本阶段整理出的全部引用（不影响法条核验），by_party 只是给每条引用补一句「对甲方/乙方有利」的归属说明，favor 只能填「甲方」「乙方」「双方均相关」三者之一。对当前服务对象不利的条文同样要列进 by_party，不许只拣有利的写。

案情材料如下。"""
        ),
    ),
    DefaultPrompt(
        key="strategy",
        title="第三阶段：应诉思路",
        content=(
            COMMON_GUARD
            + """

请基于以下案情梳理与法规整理结果，给出应诉思路，严格使用如下 JSON 结构（只输出 JSON）：
{
  "positions": ["抗辩/主张要点1", "要点2"],
  "defense_arguments": [{"point": "抗辩观点", "basis": "依据（事实或法律，法律须给名称+条文号，不确定标注【待核实】）"}],
  "evidence_directions": [{"item": "需要补充的证据", "purpose": "证明目的"}],
  "risks": [{"risk": "风险点", "level": "高/中/低", "mitigation": "应对建议"}],
  "next_steps": ["下一步建议"],
  "by_party": {
    "party_a": {
      "positions": ["甲方的抗辩/主张要点"],
      "defense_arguments": [{"point": "甲方的抗辩观点", "basis": "依据（法律须给名称+条文号）"}],
      "evidence_directions": [{"item": "甲方要补的证据", "purpose": "证明目的"}],
      "risks": [{"risk": "甲方的风险点", "level": "高/中/低", "mitigation": "应对建议"}]
    },
    "party_b": {
      "positions": ["乙方的抗辩/主张要点"],
      "defense_arguments": [{"point": "乙方的抗辩观点", "basis": "依据（法律须给名称+条文号）"}],
      "evidence_directions": [{"item": "乙方要补的证据", "purpose": "证明目的"}],
      "risks": [{"risk": "乙方的风险点", "level": "高/中/低", "mitigation": "应对建议"}]
    }
  }
}

说明：
- 顶部那层 positions / defense_arguments / evidence_directions / risks 填**当前服务对象**的思路；
  双方立场时顶端这层可以留空数组，内容写进 by_party 的 party_a / party_b 两套里。
- by_party 只在双方立场时使用；单方立场时不必输出它。

"""
            + ANTI_HALLUCINATION_RULES
            + """
案情材料如下。"""
        ),
    ),
)

PROMPT_KEYS = tuple(p.key for p in DEFAULT_PROMPTS)


# --------------------------------------------------------------------------- #
# 老部署的内置提示词升级
# --------------------------------------------------------------------------- #
# 为什么需要：内置提示词只在「缺这个 key」时写入数据库，所以本次升级前就存在的
# 部署会永远停在旧版内置值上——旧 summarize 没有 stance_note、还写着
# 「当事人姓名、公司名称是分析所必需的，请原样保留，不要替换」，与拼音化名策略
# 直接冲突（模型会被要求还原真实姓名，基于化名的分析随之失真）。
#
# 判定「要不要覆盖」的规则只有一条：**内容仍等于某个历史内置版本**才覆盖，
# 人工改过的一律不动——后台里编辑过的提示词是用户的资产。
#
# 加一次内置版本升级时：把**被替换掉的那份正文**的 sha256（strip 后计算）
# 追加进对应 key 的集合，再改 DEFAULT_PROMPTS 里的正文。顺序不能反，
# 否则老库会被判断成「人工修改」而永远不升级。
LEGACY_CONTENT_HASHES: dict[str, frozenset[str]] = {
    # v1：直呼「当事人姓名、公司名称…原样保留」，无 stance_note
    "summarize": frozenset(
        {"e1a59a637e1248c1fdb59b2c083581f22fb8d2ce40899651a110158d3ccae1fe"}
    ),
    # v1：无 by_party
    "legal_basis": frozenset(
        {"328c2b25146d2743b868bdaaf087feb4b8fe6f15eaf2f5dc075e12eb9cf2902c"}
    ),
    "strategy": frozenset(
        {"ed2e416e6795639d8383b0c898072838ab75efc0f2cc06f66a3e93dde0829626"}
    ),
}

# 哈希兜底：老库的正文可能因编辑器/复制粘贴带进空白差异，指纹对不上就漏升级。
# 这几句话只在旧版内置里出现过，命中即视为「未被人工改过的旧默认」。
STALE_MARKERS: dict[str, tuple[str, ...]] = {
    "summarize": ("请原样保留，不要替换",),
}


def content_hash(text: str) -> str:
    """提示词正文的指纹（去首尾空白后计算，容忍粘贴带来的行尾差异）。"""
    return hashlib.sha256((text or "").strip().encode("utf-8")).hexdigest()


def is_stale_default(key: str, content: str) -> bool:
    """这份库内正文是不是「还没被人工改过的旧版内置」？"""
    current = next((p.content for p in DEFAULT_PROMPTS if p.key == key), None)
    if current is None or (content or "") == current:
        return False
    if content_hash(content) in LEGACY_CONTENT_HASHES.get(key, frozenset()):
        return True
    return any(marker in (content or "") for marker in STALE_MARKERS.get(key, ()))
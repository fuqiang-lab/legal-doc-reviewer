"""内置提示词模板（首次启动写入 ``prompt_template`` 表，之后由后台人工编辑）。

``legal_basis`` 的「反幻觉」约束是硬性要求（方案 2.3）：
引用法条必须给出**法律名称 + 条文号 + 来源**，无法确认的必须标注「待核实」。
宁可标注不确定，绝不允许编造法条。
"""

from __future__ import annotations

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
  "disputes": ["争议焦点1", "争议焦点2"],
  "timeline": [{"date": "YYYY-MM-DD 或原文表述", "event": "事件描述"}],
  "key_facts": ["关键事实1", "关键事实2"],
  "parties": [{"name": "当事人化名（原样沿用，如 ZS、HNGS_A）", "role": "原告/被告/第三人等"}],
  "amounts": ["涉及金额及表述"],
  "missing_info": ["材料中缺失但分析所需的信息"],
  "skipped_attachments": ["未能参与分析的附件及原因（如为图片且模型不支持）"]
}

注意：
- 材料中的方括号占位符（如 [身份证#1]、[手机号#1]）是已脱敏的隐私信息，请在分析中原样沿用这些占位符，不要猜测其真实内容。
- 当事人姓名（如 ZS、LS）与公司名称（如 HNGS、HNGS_A）已替换为**拼音首字母化名**：请在分析中原样沿用这些化名，不要猜测、还原或改写其真实名称。名称末尾的 _A/_B 用于区分首字母相同的不同主体，不可省略。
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
  "verify_note": "核实说明：列出所有 confidence 为 to_verify 的条目及不确定原因"
}

"""
            + ANTI_HALLUCINATION_RULES
            + """
6. 如果某个争议焦点你找不到确定的法律依据，就在 laws 里给出 confidence="to_verify" 的条目，并在 content 中说明"未找到明确条文，以下为相关原则性规定"。
7. laws 只保留与争议焦点直接相关的条文，同一部法律的同一条文只列一次（后面的争议点合并写进 relevance），content 概括要点即可，不要整条照抄——输出被截断会导致整个结果不可用。
8. 法律名称必须写全称（例如「中华人民共和国民法典」而不是「民法典」），条文号必须写规范中文序号（例如「第五百七十七条」），便于系统按库核验。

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
  "next_steps": ["下一步建议"]
}

"""
            + ANTI_HALLUCINATION_RULES
            + """
案情材料如下。"""
        ),
    ),
)

PROMPT_KEYS = tuple(p.key for p in DEFAULT_PROMPTS)
"""分析立场（代表甲方 / 代表乙方 / 双方立场分别分析）。

提交页让用户选立场，**后续三个阶段（案情分析、法规整理、应诉思路）都按所选立场展开**：
应诉思路里的「抗辩要点」「举证方向」「风险提示」天然有方向性，没有立场就没有落点。

三个取值的语义：

* ``party_a``：站在甲方一侧，只写甲方的利益与风险；
* ``party_b``：站在乙方一侧，只写乙方的利益与风险；
* ``both``：甲乙双方分别分析，结果里**两个立场都写，且分开写**。

``both`` 刻意**不**拆成跑两遍：拆开会让「案情与文件分析」「法规整理」重复一遍，
token 翻倍、报告也更长。改成一次调用里同时给出两边视角：

* 第二阶段多输出一个 ``by_party`` 字段，每条引用落到「对甲方有利 / 对乙方有利 / 双方均相关」，
  第三阶段据此分别写攻守两套思路。这样「按立场分析」在报告里是**看得见**的，
  而不是只写在提示词里靠模型自觉；
* 第二阶段的 ``laws`` 结构与单方立场保持一致，其他解析、核验、渲染路径不用分叉。

本模块只依赖标准库（见 AGENTS.md 第 2 条），提示词注入逻辑全部集中在这里，
测试可以直接单测，不需要 DB / 网络。
"""

from __future__ import annotations

STANCE_PARTY_A = "party_a"
STANCE_PARTY_B = "party_b"
STANCE_BOTH = "both"
STANCE_DEFAULT = STANCE_BOTH
# 提交页**预选**哪一项，与上面的兜底值是两件事：
# 页面上默认选中甲方（多数委托方是甲方，省一次点击）；
# 而 ``normalize_stance`` 的兜底仍是 both —— 表单没传/传坏值时不能悄悄按甲方分析。
STANCE_UI_DEFAULT = STANCE_PARTY_A
STANCES = (STANCE_PARTY_A, STANCE_PARTY_B, STANCE_BOTH)

# 中文标签：页面、报告、导出共用一套，免得同一个立场在不同地方叫法不一致
STANCE_LABELS: dict[str, str] = {
    STANCE_PARTY_A: "代表甲方",
    STANCE_PARTY_B: "代表乙方",
    STANCE_BOTH: "双方立场分别分析",
}

# 侧别（party_a / party_b）与中文侧别的映射，双方对照表与渲染共用
SIDE_TEXT = {STANCE_PARTY_A: "甲方", STANCE_PARTY_B: "乙方"}

# by_party 里每条的 favor 取值 -> 显示文字
FAVOR_OPTIONS = ("甲方", "乙方", "双方均相关")
FAVOR_UNKNOWN = "未标注"


def normalize_stance(value: str | None) -> str:
    """把表单/历史数据里的立场收敛为合法值。

    未提交、空串、拼错一律落到 ``both``（默认按双方分析）：
    这是信息量最大、也最不会误导用户的一档——只写一方立场却让人
    以为看全了，比多写一半更容易出问题。历史任务（新增字段前）同样落到这里。
    """
    text = (value or "").strip().lower()
    if text in STANCES:
        return text
    aliases = {
        # 方便调用方传中文/短名（脚本、CLI、旧调用方）
        "甲方": STANCE_PARTY_A,
        "代表甲方": STANCE_PARTY_A,
        "a": STANCE_PARTY_A,
        "乙方": STANCE_PARTY_B,
        "代表乙方": STANCE_PARTY_B,
        "b": STANCE_PARTY_B,
        "双方": STANCE_BOTH,
        "分别": STANCE_BOTH,
        "双方立场": STANCE_BOTH,
    }
    return aliases.get(text, STANCE_DEFAULT)


def stance_label(value: str | None) -> str:
    """立场的中文标签，用于页面徽标、报告抬头与导出。"""
    return STANCE_LABELS[normalize_stance(value)]


def is_both(value: str | None) -> bool:
    return normalize_stance(value) == STANCE_BOTH


# --------------------------------------------------------------------------- #
# 提示词里的立场段落
# --------------------------------------------------------------------------- #
_COMMON_RULES = """\
【解读约定】
1. 材料里的「甲方」「乙方」标签在脱敏后会原样保留（如「甲方：XXX」），据此判断谁在前面、谁在后面。
2. 如果材料没有写明「甲方」「乙方」（例如起诉状写的是「原告」「被告」），
   按合同/文书里最先作为**主张方或委托方**出现的一方认定为甲方，另一方认定为乙方，
   并在第一阶段输出的 stance_note 里用一句话说明你是怎么对应的。
3. 不得因为立场而对事实作相反陈述：事实一旦与所选立场不利，必须照样写出来，
   但把它归入该立场的「风险提示」，而不是改写事实。"""


def prompt_block(stance: str | None) -> str:
    """生成注入到提示词里的立场说明（第三阶段是攻守两套，单独说明）。"""
    value = normalize_stance(stance)
    if value == STANCE_PARTY_A:
        body = """\
【本次分析的立场：代表甲方】
你站在**甲方**一侧工作，服务对象是甲方：
- 只写甲方能用的内容，不要中立地罗列双方理由；
- 应诉思路的「抗辩要点」= 甲方对乙方主张的反驳、「举证方向」= 甲方需要补强的证据、
  「风险提示」= 甲方可能败诉或吃亏的地方；
- 法规整理时说明每条依据**对甲方有利还是不利**；对甲方不利的条文同样要列出，并写明如何应对。"""
    elif value == STANCE_PARTY_B:
        body = """\
【本次分析的立场：代表乙方】
你站在**乙方**一侧工作，服务对象是乙方：
- 只写乙方能用的内容，不要中立地罗列双方理由；
- 应诉思路的「抗辩要点」= 乙方对甲方主张的反驳、「举证方向」= 乙方需要补强的证据、
  「风险提示」= 乙方可能败诉或吃亏的地方；
- 法规整理时说明每条依据**对乙方有利还是不利**；对乙方不利的条文同样要列出，并写明如何应对。"""
    else:
        body = """\
【本次分析的立场：双方立场分别分析】
请**同时**站在甲乙两侧分别分析，两边的内容必须能区分开、不能混写：
- 凡是「某一方的观点/证据/风险」，都要写清是甲方还是乙方；
- 同一组事实，从甲方看和从乙方看分别是什么结论，都要给出；
- 不要用「双方各有道理」这类和稀泥的写法代替具体分析。"""
    return body + "\n\n" + _COMMON_RULES


def strategy_prompt_block(stance: str | None) -> str:
    """第三阶段的立场说明：``both`` 要求分别写两套思路，单方立场沿用通用说明。"""
    if not is_both(stance):
        return prompt_block(stance)
    return """\
【本次分析的立场：双方立场分别分析】
请把「甲乙双方」**分别**写成两套独立的应诉思路，两边都要能直接拿去用：
- 甲方立场：甲方的主张、对乙方的抗辩、甲方要补的证据、甲方的风险；
- 乙方立场：乙方的主张、对甲方的抗辩、乙方要补的证据、乙方的风险；
- 同一争点双方各自怎么打要能对上：甲方说 A，乙方应给出针对 A 的反驳（反之亦然）；
- 不要出现「双方均应…」这种只能交给中立裁判者的结论。

""" + _COMMON_RULES


# --------------------------------------------------------------------------- #
# 报告渲染：双方立场的对照块
# --------------------------------------------------------------------------- #
def favor_bucket(raw: object) -> str:
    """把模型写的 favor 落到固定三档；认不出的单独放「未标注」，不丢弃。"""
    text = str(raw or "").strip()
    for option in FAVOR_OPTIONS:
        if option in text:
            return option
    return FAVOR_UNKNOWN


def render_strategy_parties(parsed: dict | None) -> str:
    """渲染双方立场的第三阶段结果（``by_party``）。

    只在 ``stance == both`` 时调用：单方立场的报告不该出现对方的思路，否则等于把
    用户没要的立场混进结论里。

    返回空串表示「模型没有给出 by_party」——调用方据此回落到通用的
    ``positions`` / ``defense_arguments`` 渲染，并在报告里说明降级原因（不静默）。
    """
    if not isinstance(parsed, dict):
        return ""
    by_party = parsed.get("by_party")
    if not isinstance(by_party, dict):
        return ""

    blocks: list[str] = []
    for side in (STANCE_PARTY_A, STANCE_PARTY_B):
        data = by_party.get(side)
        if not isinstance(data, dict):
            continue
        head = f"### {SIDE_TEXT[side]}立场"
        lines: list[str] = []
        if data.get("positions"):
            lines.append("**主张与立场**")
            lines.extend(f"- {str(x).strip()}" for x in data["positions"] if str(x).strip())
        for key, title in (("defense_arguments", "抗辩要点"), ("evidence_directions", "举证方向")):
            items = data.get(key) or []
            if items:
                lines.append(f"\n**{title}**")
                for item in items:
                    if isinstance(item, dict):
                        lines.append(
                            f"- {item.get('point') or item.get('item') or ''}"
                            f"　（依据：{item.get('basis') or item.get('purpose') or '未注明'}）"
                        )
                    else:
                        lines.append(f"- {item}")
        if data.get("risks"):
            lines.append("\n**风险提示**")
            for item in data["risks"]:
                if isinstance(item, dict):
                    lines.append(
                        f"- [{item.get('level', '?')}] {item.get('risk', '')}　应对：{item.get('mitigation', '')}"
                    )
                else:
                    lines.append(f"- {item}")
        if data.get("next_steps"):
            lines.append("\n**下一步**")
            lines.extend(f"- {x}" for x in data["next_steps"])
        if lines:
            blocks.append(head + "\n" + "\n".join(lines))

    if not blocks:
        return ""
    out = ["**双方立场分别如下**（对方立场不代表本方案的建议）", ""]
    out.extend(blocks)
    if parsed.get("next_steps"):
        out.append("\n**共同下一步**")
        out.extend(f"- {x}" for x in parsed["next_steps"])
    return "\n".join(out)


def legal_by_party_block(parsed: dict | None) -> dict[str, list[str]]:
    """第二阶段的 ``by_party``：{甲方: [...], 乙方: [...], 未标注: [...]}。

    只收录能落到三档的条目；返回空字典表示模型没给这个字段。
    """
    if not isinstance(parsed, dict):
        return {}
    raw = parsed.get("by_party")
    if not isinstance(raw, list):
        return {}
    out: dict[str, list[str]] = {}
    for item in raw:
        if not isinstance(item, dict):
            continue
        citation = f"《{str(item.get('law_name', '')).strip('《》 ')}》{str(item.get('article', '')).strip()}"
        note = str(item.get("note") or item.get("relevance") or "").strip()
        bucket = favor_bucket(item.get("favor"))
        out.setdefault(bucket, []).append(citation + (f"：{note}" if note else ""))
    return out
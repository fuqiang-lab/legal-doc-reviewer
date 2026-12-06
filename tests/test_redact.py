"""脱敏有效性测试（验收 A3）与规则文档可编辑性测试。

A3 判定：样本输入输出不含原敏感串，占位符与记录一致。
"""

from __future__ import annotations

import re

import pytest

from app.services import redact
from app.services.default_redaction_rules import RULES_MD
from app.services.redact_rules import load_rules, parse_rules, save_rules_document

ID_CARD = "110101199003078234"
PHONE = "13812345678"
BANK_CARD = "6222 0212 3456 7890"
USCC = "91350211M000100Y43"
EMAIL = "zhangsan@example.com"
PLATE = "京A12345"

SAMPLE = (
    f"原告张某，身份证号 {ID_CARD}，联系电话 {PHONE}，"
    f"邮箱 {EMAIL}，银行账户 {BANK_CARD}，"
    f"现住北京市朝阳区建国路88号，名下车辆 {PLATE}，"
    f"被告公司统一社会信用代码 {USCC}。"
    f"被告李某身份证同样为 {ID_CARD}（同一人重复出现）。"
)


@pytest.fixture()
def parsed():
    result = parse_rules(RULES_MD)
    assert result.errors == (), f"默认规则文档应无解析错误：{result.errors}"
    return result


def test_default_rules_parse_without_error(parsed):
    assert len(parsed.rules) >= 8
    # 优先级从小到大排序
    priorities = [r.priority for r in parsed.rules]
    assert priorities == sorted(priorities)


def test_a3_no_sensitive_string_survives(parsed):
    res = redact.redact_text(SAMPLE, parsed.rules)
    for secret in (ID_CARD, PHONE, BANK_CARD.replace(" ", ""), USCC, EMAIL, PLATE):
        assert secret not in res.text, f"脱敏后仍含敏感串 {secret}"
    # 银行卡号的空格分隔形式也不能残留
    assert "6222 0212 3456 7890" not in res.text


def test_a3_placeholders_match_records(parsed):
    res = redact.redact_text(SAMPLE, parsed.rules)
    # 占位符型（身份证/手机号…）用 [类型#序号]；化名型（人名/公司名）用拼音首字母。
    # 两类都要「文本里出现的」与「替换记录里的」完全一致。
    bracket_in_text = set(re.findall(r"\[[^\]]+#\d+\]", res.text))
    bracket_in_records = {i.placeholder for i in res.items if i.placeholder.startswith("[")}
    assert bracket_in_text == bracket_in_records, "占位符与替换记录不一致"

    alias_in_records = {i.placeholder for i in res.items if not i.placeholder.startswith("[")}
    for code in alias_in_records:
        assert code in res.text, f"化名 {code} 不在脱敏后文本中"
        assert code.isascii() and code.replace("_", "").isalpha(), f"化名应是拼音首字母：{code}"

    # 每种类型的序号从 1 开始连续编号（仅占位符型）
    for kind in {i.kind for i in res.items if i.placeholder.startswith("[")}:
        nums = sorted(
            int(m.group(1))
            for m in (
                re.match(rf"\[{re.escape(kind)}#(\d+)\]$", i.placeholder)
                for i in res.items
                if i.placeholder.startswith("[")
            )
            if m
        )
        assert nums == list(range(1, len(nums) + 1)), f"{kind} 占位符序号不连续：{nums}"


def test_same_value_reuses_same_placeholder(parsed):
    res = redact.redact_text(SAMPLE, parsed.rules)
    id_items = [i for i in res.items if i.kind == "身份证"]
    assert len(id_items) == 1, "同一身份证号在全文应只生成一个占位符"
    assert res.text.count("[身份证#1]") == 2, "两处出现应都替换为同一个占位符"
    assert res.hit_count > res.count, "命中次数应大于去重后的实体数"


def test_origin_snippet_truncated_to_20_chars(parsed):
    long_number = "6222021234567890123"  # 19 位
    res = redact.redact_text(f"卡号：{long_number}", parsed.rules)
    assert res.items, "应命中银行卡规则"
    for item in res.items:
        assert len(item.origin_snippet) <= 20


def test_id_card_not_swallowed_by_bank_card_rule(parsed):
    """优先级：身份证(10) 必须先于银行卡(50) 命中，否则 18 位数字会被当成卡号。"""
    res = redact.redact_text(f"身份证 {ID_CARD}", parsed.rules)
    kinds = [i.kind for i in res.items]
    assert kinds == ["身份证"], f"身份证被错误归类：{kinds}"


def test_person_names_become_pinyin_initials(parsed):
    """人名按拼音首字母化名：「原告张三」→「原告ZS」，角色词原样保留。"""
    res = redact.redact_text("原告张三诉被告李四，第三人王五。", parsed.rules)
    assert "张三" not in res.text and "李四" not in res.text and "王五" not in res.text
    assert "原告ZS" in res.text
    assert "被告LS" in res.text
    # 「诉」字不能被吃掉，否则句子结构就断了
    assert "诉" in res.text


def test_company_names_become_xxx(parsed):
    """公司名按约定替换为 XXX（不再保留拼音首字母）。"""
    res = redact.redact_text("被告北京华夏腾达建筑工程有限公司拒不付款。", parsed.rules)
    assert "北京华夏腾达建筑工程有限公司" not in res.text
    assert "华夏腾达" not in res.text
    assert "XXX拒不付款。" in res.text
    # 角色词保留
    assert "被告XXX" in res.text


def test_company_suffix_stripped_before_initials():
    """拼音化名能力保留（自定义规则写 company 时仍用），但不影响默认的 XXX 约定。"""
    from app.services import pinyin

    assert pinyin.company_code("华南公司") == "HNGS"
    assert pinyin.company_code("华南建筑工程有限公司") == "HNJZGCGS"
    assert pinyin.company_code("华能集团有限公司") == "HNJT"
    assert pinyin.company_code("华东集团") == "HDJT"
    assert pinyin.person_code("张三") == "ZS"
    assert pinyin.person_code("王小明") == "WXM"


def test_same_initials_share_one_xxx(parsed):
    """首字母相同的不同公司不再用 _A/_B 区分——区分本身就是可识别信息。"""
    res = redact.redact_text("华南公司诉华农公司，华能集团有限公司参与调解。", parsed.rules)
    assert "华南" not in res.text and "华农" not in res.text and "华能" not in res.text
    assert "_A" not in res.text and "_B" not in res.text
    # 两家名字都换成 XXX，「诉」保留，句子结构不断
    assert "XXX诉XXX" in res.text


def test_same_company_reuses_same_alias(parsed):
    """同一公司重复出现时仍替换为同一个 XXX。"""
    res = redact.redact_text("华南公司起诉，华南公司败诉。", parsed.rules)
    assert res.text.count("XXX") == 2
    assert "华南" not in res.text


def test_role_prefix_not_swallowed_into_company(parsed):
    """角色词不能被吞进 XXX：「被告…有限公司」→「被告XXX」而不是「被XXX」。"""
    res = redact.redact_text("被告天津华夏建筑工程有限公司拒不付款。", parsed.rules)
    assert res.text.startswith("被告XXX"), res.text


def test_company_regex_keeps_two_entities_apart(parsed):
    """回归：公司名正则不能把「A公司诉B公司」吞成一个长名。"""
    res = redact.redact_text("华南公司诉华农公司。", parsed.rules)
    assert res.text == "XXX诉XXX。"


def test_alias_record_does_not_store_raw_name(parsed):
    """红线：人名/公司名的原文片段不得落进脱敏记录（只记化名）。"""
    res = redact.redact_text("原告张三诉被告北京华夏腾达建筑工程有限公司。", parsed.rules)
    for item in res.items:
        if item.kind in ("人名", "公司"):
            assert item.origin_snippet == item.placeholder, "化名型记录不应保留原文片段"
            assert "张三" not in item.origin_snippet
            assert "华夏腾达" not in item.origin_snippet


def test_number_roles_not_mistaken_for_company(parsed):
    """「被告公司」这类说法不应把公司名规则打偏，也不应误伤普通句子。"""
    plain = "本合同自双方签字之日起生效。"
    assert redact.redact_text(plain, parsed.rules).text == plain


def test_adjacent_names_all_redacted(parsed):
    """回归：相邻角色词之间的人名必须逐个命中。

    早期版本里「原告张三原告李四」只会命中一个，且把「张三原告」当成姓名（ZSYG）。
    """
    res = redact.redact_text("原告张三原告李四", parsed.rules)
    assert res.text == "原告ZS原告LS"


def test_repeated_same_name_reuses_alias(parsed):
    """同一人重复出现复用同一化名，且只产生一条记录。"""
    res = redact.redact_text("原告张三原告张三原告张三", parsed.rules)
    assert res.text.count("ZS") == 3
    assert len([i for i in res.items if i.kind == "人名"]) == 1


def test_role_word_not_swallowed_into_name(parsed):
    """姓名里不能混进角色词：「原告王小红」应是 WXH 而不是别的。"""
    res = redact.redact_text("原告王小红诉被告张三丰。", parsed.rules)
    assert "原告WXH" in res.text
    assert "被告ZSF" in res.text


def test_same_person_in_two_roles_gets_one_alias(parsed):
    """回归：同一人在不同角色下出现只有一个化名。

    早期版本按**整段匹配串**（「原告张三」/「被告张三」）去重，同一个人被拆成
    ZS_A / ZS_B，模型会把一个人当成两个当事人。去重键必须是姓名本体。
    """
    res = redact.redact_text("原告张三与被告张三系同一人。", parsed.rules)
    assert res.text == "原告ZS与被告ZS系同一人。"
    assert "_A" not in res.text and "_B" not in res.text
    assert len([i for i in res.items if i.kind == "人名"]) == 1, "同一人只应记一条"


def test_first_letter_clash_still_gets_suffix(parsed):
    """首字母相同的**不同**人仍要加 _A/_B 区分——修上面那条不能把这条改坏。"""
    res = redact.redact_text("原告张三与被告张四。", parsed.rules)
    assert "原告ZS_A" in res.text, res.text
    assert "被告ZS_B" in res.text, res.text


@pytest.mark.parametrize(
    "text,expected",
    [
        ("证人李四，出庭作证。", "证人LS，出庭作证。"),
        ("法定代表人王五，签署合同。", "法定代表人WW，签署合同。"),
        ("当事人赵六，无异议。", "当事人ZL，无异议。"),
        ("委托代理人孙七，到庭。", "委托代理人SQ，到庭。"),
    ],
)
def test_role_words_not_counted_as_name(parsed, text, expected):
    """回归：规则里的人名角色词必须整段保留，不能算进化名（「证人李四」≠ ZRLS）。"""
    assert redact.redact_text(text, parsed.rules).text == expected


def test_name_tail_verb_is_not_part_of_name(parsed):
    """回归：姓名不能被后面的动词粘住（「原告张三起诉」→ ZSQ 会改坏句子）。"""
    res = redact.redact_text("原告张三起诉被告李四。", parsed.rules)
    assert res.text == "原告ZS起诉被告LS。", res.text


@pytest.mark.parametrize(
    "text,expected",
    [
        # 姓名后紧跟动词（无标点）时也要命中，否则整句漏脱敏
        ("证人李四出庭作证。", "证人LS出庭作证。"),
        ("被告王五签发文件。", "被告WW签发文件。"),
        ("原告张三未到庭。", "原告ZS未到庭。"),
    ],
)
def test_name_followed_by_verb_is_redacted(parsed, text, expected):
    """回归：单字动词也算姓名边界，不能因为后面没标点就漏脱敏。"""
    assert redact.redact_text(text, parsed.rules).text == expected


@pytest.mark.parametrize(
    "text,expected",
    [
        ("原告欧阳娜娜，出庭。", "原告OYNN，出庭。"),
        ("原告张三丰，出庭。", "原告ZSF，出庭。"),
    ],
)
def test_tail_trim_keeps_three_and_four_char_names(parsed, text, expected):
    """尾部去动词必须停在 2 字：三字名、复姓四字名不能被削短。"""
    assert redact.redact_text(text, parsed.rules).text == expected


def test_role_prefixes_cover_person_rule_document():
    """一致性守卫：「人名」规则里的角色词必须都在 ``pinyin.ROLE_PREFIXES`` 里。

    两处一旦不同步，漏掉的角色词就会被算成姓名本体（``证人李四`` → ``ZRLS``）。
    改规则文档的人不会想到还要改 pinyin.py，所以用测试盯住。
    """
    from app.services import pinyin

    section = RULES_MD.split("## 人名", 1)[1].split("```regex", 1)[1].split("```", 1)[0]
    head = section.split("[：:\\s]{0,3}")[0]  # (?:原告|被告|…)
    words = re.findall(r"[\u4e00-\u9fa5]{2,6}", head)
    assert words, "没能从规则文档里解析出人名角色词"
    missing = [w for w in words if w not in pinyin.ROLE_PREFIXES]
    assert not missing, f"规则里有、ROLE_PREFIXES 里没有：{missing}，会被算进化名"


def test_empty_and_plain_text(parsed):
    assert redact.redact_text("", parsed.rules).text == ""
    plain = "本合同自双方签字之日起生效。"
    assert redact.redact_text(plain, parsed.rules).text == plain


# --------------------------------------------------------------------------- #
# 地名 / 工程名称 / 工程地点 / 甲乙方（真实脱敏件回归）
# --------------------------------------------------------------------------- #
CONTRACT_SAMPLE = """工程名称：小营盘村土地苫盖及建设围挡项目
工程地点：天津市津南区小营盘村
5、质量以及技术要求：合格。按天津市工程建设标准验收。
8.5乙方按天津市有关文件规定承担其施工人员的人身保险等费用。
"""
CONTRACT_LEAKS = ("小营盘", "天津市", "津南区", "苫盖及建设围挡项目")


def test_contract_project_name_masked(parsed):
    res = redact.redact_text("工程名称：小营盘村土地苫盖及建设围挡项目", parsed.rules)
    assert res.text == "工程名称：XXX", res.text


def test_contract_site_masked(parsed):
    """工程地点整段替换，不要求有门牌号（详细地址规则要求「路+门牌号」，这里会漏）。"""
    res = redact.redact_text("工程地点：天津市津南区小营盘村", parsed.rules)
    assert res.text == "工程地点：XXX", res.text


def test_bare_city_name_masked(parsed):
    """正文里裸写的地级市也要替换，否则换个村名仍能定位到项目。"""
    res = redact.redact_text("合格。按天津市工程建设标准验收。", parsed.rules)
    assert "天津市" not in res.text
    assert res.text == "合格。按XXX工程建设标准验收。", res.text


def test_full_contract_has_no_place_leak(parsed):
    """端到端：整段合同脱敏后不得残留任何地名/项目名。"""
    res = redact.redact_text(CONTRACT_SAMPLE, parsed.rules)
    for leaked in CONTRACT_LEAKS:
        assert leaked not in res.text, f"脱敏后仍残留「{leaked}」：{res.text}"


def test_statute_names_not_masked(parsed):
    """法规名称不是地名：《XX市…条例》不能被当成地名吃掉。"""
    text = "依照《中华人民共和国合同法》和《天津市建筑市场管理条例》执行。"
    assert redact.redact_text(text, parsed.rules).text == text


def test_party_label_kept_and_name_masked(parsed):
    """甲方/乙方标签保留、名称换 XXX；无冒号的条款指代不被误伤。"""
    res = redact.redact_text("甲方：天津华夏建设发展有限公司\n乙方：张三", parsed.rules)
    assert "甲方：XXX" in res.text
    assert "天津华夏" not in res.text
    clause = "7.1甲方对乙方施工质量及进度进行监督和控制。"
    assert redact.redact_text(clause, parsed.rules).text == clause, "条款里的「甲方/乙方」不是字段，不能替换"


def test_geography_without_han_boundary_not_forced(parsed):
    """地名后紧跟汉字也要命中（早期版本用 `(?!汉字)` 会让「天津市有关文件」整条让位）。"""
    res = redact.redact_text("乙方按天津市有关文件规定承担费用。", parsed.rules)
    assert "天津市" not in res.text


# --------------------------------------------------------------------------- #
# 规则文档可编辑（人工编辑 Markdown）
# --------------------------------------------------------------------------- #
CUSTOM_DOC = """# 我的规则

## 规则列表

## 案号 | 案号 | 10
```regex
[（(]\\d{4}[）)]京\\d{4}民初\\d+号
```
自定义案号规则。

## 身份证号 | 身份证 | 20
```regex
(?<!\\d)[1-9]\\d{5}(?:19|20)\\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\\d|3[01])\\d{3}[\\dXx](?!\\d)
```
"""


def test_custom_rule_document_takes_effect():
    res = redact.redact("本案（2023）京0105民初12345号，被告身份证 110101199003078234。", CUSTOM_DOC)
    assert "[案号#1]" in res.text
    assert "[身份证#1]" in res.text
    assert "2023）京0105民初12345号" not in res.text


def test_broken_rule_is_reported_not_fatal():
    doc = """## 规则列表

## 坏规则 | 坏类型 | 10
```regex
([unclosed
```

## 手机号 | 手机号 | 20
```regex
(?<!\\d)1[3-9]\\d{9}(?!\\d)
```
"""
    result = parse_rules(doc)
    assert len(result.rules) == 1, "坏规则应被跳过，好规则仍生效"
    assert any("坏规则" in e for e in result.errors)
    res = redact.redact("电话 13812345678", doc)
    assert "13812345678" not in res.text


def test_rule_missing_regex_block_is_reported():
    doc = """## 规则列表

## 没有正则 | 类型 | 10
只有说明文字。

## 手机号 | 手机号 | 20
```regex
(?<!\\d)1[3-9]\\d{9}(?!\\d)
```
"""
    result = parse_rules(doc)
    assert any("没有 regex 代码块" in e for e in result.errors)


def test_rule_order_follows_priority_not_document_order():
    doc = """## 规则列表

## 先写但优先级低 | 类型B | 90
```regex
\\d{6}
```

## 后写但优先级高 | 类型A | 10
```regex
\\d{6}
```
"""
    result = parse_rules(doc)
    assert [r.kind for r in result.rules] == ["类型A", "类型B"]


def test_rules_file_roundtrip(tmp_path):
    """规则文件读写：保存后 load_rules 立刻生效（后台编辑链路）。"""
    save_rules_document(CUSTOM_DOC)
    loaded = load_rules()
    assert any(r.kind == "案号" for r in loaded.rules)


def test_save_rejects_document_without_rules():
    with pytest.raises(ValueError, match="拒绝保存"):
        save_rules_document("# 空文档\n\n没有任何规则。\n")


def test_preview_helper_returns_items():
    doc = CUSTOM_DOC + """
## 手机号 | 手机号 | 30
```regex
(?<!\\d)1[3-9]\\d{9}(?!\\d)
```
"""
    out = redact.preview("电话 13812345678", doc)
    assert out["count"] == 1
    assert out["text"] != "电话 13812345678"
    assert out["errors"] == []
    assert out["items"][0]["kind"] == "手机号"
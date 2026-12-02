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


def test_company_names_become_pinyin_initials(parsed):
    """公司名按拼音首字母化名：华南公司 → HNGS（去掉「有限公司」等组织形式词）。"""
    res = redact.redact_text("被告北京华夏腾达建筑工程有限公司拒不付款。", parsed.rules)
    assert "北京华夏腾达建筑工程有限公司" not in res.text
    assert "BJHXTDJZGCGS" in res.text
    # 角色词保留
    assert res.text.startswith("被告BJHXTDJZGCGS")


def test_company_suffix_stripped_before_initials():
    """取首字母前剥掉组织形式后缀，但「公司」「集团」二字保留参与。"""
    from app.services import pinyin

    assert pinyin.company_code("华南公司") == "HNGS"
    assert pinyin.company_code("华南建筑工程有限公司") == "HNJZGCGS"
    assert pinyin.company_code("华能集团有限公司") == "HNJT"
    assert pinyin.company_code("华东集团") == "HDJT"
    assert pinyin.person_code("张三") == "ZS"
    assert pinyin.person_code("王小明") == "WXM"


def test_same_initials_get_ab_suffix(parsed):
    """首字母相同的不同主体必须靠 _A/_B 区分，否则会被误读成同一个。"""
    res = redact.redact_text("华南公司诉华农公司，华能集团有限公司参与调解。", parsed.rules)
    assert "HNGS_A" in res.text and "HNGS_B" in res.text
    # 首字母不同的华能集团不应被加后缀
    assert "HNJT" in res.text and "HNJT_" not in res.text
    # 「诉」保留
    assert "HNGS_A诉HNGS_B" in res.text


def test_same_company_reuses_same_alias(parsed):
    """同一公司在全文复用同一个化名，不会因为重复出现而另起编号。"""
    res = redact.redact_text("华南公司起诉，华南公司败诉。", parsed.rules)
    assert res.text.count("HNGS") == 2
    items = [i for i in res.items if i.kind == "公司"]
    assert len(items) == 1, "同一公司只应产生一条脱敏记录"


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


def test_empty_and_plain_text(parsed):
    assert redact.redact_text("", parsed.rules).text == ""
    plain = "本合同自双方签字之日起生效。"
    assert redact.redact_text(plain, parsed.rules).text == plain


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
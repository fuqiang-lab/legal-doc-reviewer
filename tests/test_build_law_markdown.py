"""法规库转换脚本的标题/切分逻辑测试。

这些用例来自 D:\\Laws 实际踩到的问题：
* 司法解释标题被硬回车断成多行 → 索引里出现 161 个同名「最高人民法院」；
* MarkItDown 标题带「# 」前缀；
* 少数文档正文直接以「目录」或条文开头 → 标题被错取。

测试直接调用脚本里的纯函数，不读取真实法规库。
"""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import build_law_markdown as b  # noqa: E402


# --------------------------------------------------------------------------- #
# 标题提取
# --------------------------------------------------------------------------- #
def test_single_line_title():
    lines = ["中华人民共和国保险法", "（1995年6月30日……通过）", "第一章 总则", "第一条 正文。"]
    assert b.pick_title(lines, "回退") == "中华人民共和国保险法"


def test_multiline_title_is_joined():
    """司法解释的标题被硬回车断成多行，必须拼成完整全称。"""
    lines = [
        "最高人民检察院",
        "关于“人民检察院发出《通知立案书》时，应当将有关证明应该立案的材料移送公安机关”问题的批复",
        "（1998年5月7日最高人民检察院第九届检察委员会第二次会议通过）",
        "海南省人民检察院：",
    ]
    title = b.pick_title(lines, "回退")
    assert title.startswith("最高人民检察院关于")
    assert title.endswith("批复")
    assert "通过" not in title, "版本说明行不应并入标题"


def test_title_strips_markdown_heading_prefix():
    lines = ["# 北京市实施《中华人民共和国消费者权益保护法》办法", "（2013年通过）"]
    assert b.pick_title(lines, "回退") == "北京市实施《中华人民共和国消费者权益保护法》办法"


def test_title_falls_back_to_filename_when_body_starts_with_toc():
    """正文直接以「目录」开头、标题被省略时，用文件名兜底。"""
    lines = ["目 录", "第一章 总则", "第一条 为了……制定本条例。"]
    title = b.pick_title(lines, "包头市旅游条例")
    assert title == "包头市旅游条例"


def test_title_falls_back_when_body_starts_with_article():
    lines = ["第一条 为了规范活动，制定本条例。", "第二条 ……"]
    assert b.pick_title(lines, "三沙市西沙群岛爱国卫生管理办法") == "三沙市西沙群岛爱国卫生管理办法"


def test_filename_fallback_strips_notes():
    assert b._clean_filename_title("《湖南省水上交通安全条例（通过稿）》") == "《湖南省水上交通安全条例》"
    assert b._clean_filename_title("某条例（失效）") == "某条例"


# --------------------------------------------------------------------------- #
# 切分
# --------------------------------------------------------------------------- #
def test_split_marks_chapters_and_articles():
    lines = ["第一章 总则", "第一条 为了规范活动，制定本法。", "第二条 本法适用于……"]
    md, count = b.split_into_markdown(lines, "测试法")
    assert count == 2
    assert "## 第一章 总则" in md
    assert "### 第一条" in md
    assert "为了规范活动" in md


def test_split_skips_table_of_contents():
    """目录里的章节串不应被当成正文，正文从第一条开始。"""
    lines = [
        "目 录",
        "第一章 总则",
        "第二章 分则",
        "第一章 总则",
        "第一条 正文内容。",
    ]
    md, count = b.split_into_markdown(lines, "测试法")
    assert count == 1
    # 目录里的「第一章」被跳过；正文的「第一章」由 trim_to_body 决定是否保留，
    # 这里只断言条文没有被目录干扰、且内容正确
    assert "正文内容" in md


def test_split_deduplicates_repeated_body_line():
    """部分转换会同时给出「第一条 正文」和单独一行「正文」，只保留一份。"""
    lines = ["第一条 为了规范活动，制定本法。", "为了规范活动，制定本法。", "第二条 其他。"]
    md, count = b.split_into_markdown(lines, "测试法")
    assert count == 2
    assert md.count("为了规范活动，制定本法。") == 1


def test_trim_to_body_drops_header_noise():
    """RTF 头部残留（样式表、域代码）应被丢弃，正文从第一条开始。"""
    lines = ["*Normal;heading 1;", "*PAGE MERGEFORMAT", "第一条 正文内容。"]
    trimmed = b.trim_to_body(lines)
    assert trimmed[0] == "第一条 正文内容。"


# --------------------------------------------------------------------------- #
# 格式识别
# --------------------------------------------------------------------------- #
def test_detect_format_by_magic_bytes(tmp_path: Path):
    ole = tmp_path / "a.docx"
    ole.write_bytes(bytes.fromhex("d0cf11e0a1b11ae1") + b"0" * 32)
    assert b.detect_format(ole) == "ole2"

    z = tmp_path / "b.docx"
    z.write_bytes(b"PK\x03\x04" + b"0" * 32)
    assert b.detect_format(z) == "docx"

    rtf = tmp_path / "c.docx"
    rtf.write_bytes(b"{\\rtf1\\ansi hello}")
    assert b.detect_format(rtf) == "rtf"

    xml = tmp_path / "d.docx"
    xml.write_bytes(b"<?xml version=\"1.0\"?><root/>")
    assert b.detect_format(xml) == "xml"


# --------------------------------------------------------------------------- #
# 噪声过滤
# --------------------------------------------------------------------------- #
def test_noise_line_detects_binary_garbage():
    # OLE2 文件头按 UTF-16LE 解码后会产生韩文/阿拉伯文/私有区符号
    assert b.is_noise_line("ꗬÁ袉Љ倔¿ကࠀ㯲卋卋Ãࠄ繣ࠄ繣ᦈŅⲧᄸČ")
    assert b.is_noise_line("ٶٷٸ ٹٺٻ ټٽ ࠀࠁࠂ")
    assert not b.is_noise_line("第一条 为了规范保险活动，制定本法。")
    assert not b.is_noise_line("第十条 保险合同是投保人与保险人约定保险权利义务关系的协议。")


def test_clean_lines_removes_markdown_and_rtf_residue():
    raw = "  # 标题  \n\n*Normal;heading 1;\n正文一行。"
    out = b.clean_lines(raw)
    assert "# 标题" in out
    assert all("Normal" not in line for line in out)
    assert "正文一行。" in out
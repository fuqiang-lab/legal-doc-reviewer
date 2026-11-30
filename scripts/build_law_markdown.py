"""把法规库（Word 文档）批量转换为 Markdown，供纯文本检索使用。

设计要点
--------
1. **双通道转换**，覆盖两种实际格式：
   * 标准 ``.docx``（zip 容器）→ 交给 MarkItDown，保留标题/章节粒度；
   * 伪装的 ``.docx``（实为 Word97 二进制 OLE2，约占 19%）→ MarkItDown 不支持，
     直接从 ``WordDocument`` 流按 UTF-16LE 提取正文并清洗 Word 域代码。
2. **以正文首行标题为准**建索引，不信文件名：文件名模糊匹配会把
   「中华人民共和国保险法」错配到「军人保险法 / 社会保险法」，
   也会把「民法典」错配到「XX自治县施行《民法典》的变通规定」。
3. **切出条文**（``### 第X条``），使检索能精确回填「法律全称 + 条文号 + 原文」。
4. **断点续跑**：已转换且源文件未变（大小 + 修改时间一致）的直接跳过。
5. **不静默丢数据**：失败文件全部记录进索引的 ``failed`` 列表，并打印汇总。

用法
----
    python scripts/build_law_markdown.py --src D:\\Laws --out D:\\LawData\\lawdb
    python scripts/build_law_markdown.py --src D:\\Laws --out D:\\LawData\\lawdb --only 民法商法
    python scripts/build_law_markdown.py --src D:\\Laws --out D:\\LawData\\lawdb --limit 20 --force

``--out`` 必须显式给出，且应指向项目目录**之外**的公共位置：法规库供多个应用共用，
不随本仓库发布。生成后到后台「全局配置 → 法规库」填入同一路径即可。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

# --------------------------------------------------------------------------- #
# 正则：条文与章节
# --------------------------------------------------------------------------- #
_NUM = "一二三四五六七八九十百千零〇两"
ARTICLE_HEAD_RE = re.compile(rf"^第[{_NUM}]+条(?:之[{_NUM}]+)?")
CHAPTER_HEAD_RE = re.compile(rf"^第[{_NUM}]+[编章节]")
# 编/章/节都可能出现在目录里
CHAPTER_OR_SECTION_RE = re.compile(rf"^第[{_NUM}]+[编章节]")

# Word 域代码，例如 HYPERLINK "javascript:SLC(46441,0)"
_HYPERLINK_RE = re.compile(r'HYPERLINK\s+"[^"]*"')
# 除换行/制表外的控制字符
_CTRL_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
# 判断「这行是不是垃圾」：稀有字符（韩文谚文、阿拉伯文、私有区、符号、控制符等）占比过高
_RARE_CH_RE = re.compile(
    "[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af"      # 韩文
    "\u0600-\u06ff\u0750-\u077f"                      # 阿拉伯文
    "\u0b80-\u0dff"                                   # 印度系文字
    "\ue000-\uf8ff"                                   # 私有区
    "\ufffd"                                          # 替换符
    "\x00-\x1f\x7f"                                   # 控制符
    "]"
)
# 全角/中文/常规标点之外，允许这些「正常」字符
_NORMAL_CH_RE = re.compile(
    "[\u4e00-\u9fff\u3400-\u4dbf"                     # 中文
    "\uff00-\uffef"                                   # 全角标点
    "\u3000-\u303f"                                   # 中文标点
    r"0-9A-Za-z"
    r"\s\-—_.,;:!?'\"()\[\]{}<>/\\|@#$%^&*+=~`"
    "①②③④⑤⑥⑦⑧⑨⑩"                                    # 常见序号
    "]"
)


def is_noise_line(line: str) -> bool:
    """判断一行是否为二进制解码产生的垃圾行。

    正常中文法条以汉字为主（汉字占比通常 > 50%）。OLE2/RTF 文件头解码后的
    垃圾行会混入大量韩文、阿拉伯文、私有区符号、拉丁扩展字母等，
    汉字占比显著偏低 —— 用「汉字占比」判定比枚举稀有字符更可靠。
    """
    if not line:
        return True
    if ARTICLE_HEAD_RE.match(line) or CHAPTER_HEAD_RE.match(line):
        return False
    # RTF 样式表/域代码残留
    if line.startswith(("*Normal;", "*")) and len(line) < 8:
        return True
    if "*PAGE" in line or "MERGEFORMAT" in line or line.startswith("*Normal;"):
        return True

    hanzis = len(re.findall(r"[\u4e00-\u9fff]", line))
    # 短行（如「（一）」）不做占比判断，避免误杀
    if len(line) < 6:
        return False
    ratio = hanzis / len(line)
    if ratio < 0.35:
        # 汉字极少，且含大量非中文符号/扩展字符 → 垃圾行
        return True
    return False

OLE2_MAGIC = bytes.fromhex("d0cf11e0a1b11ae1")


@dataclass
class ConvertResult:
    """单个文件的转换结果。"""

    src: Path
    ok: bool
    text: str = ""
    fmt: str = ""          # docx / ole2
    error: str = ""
    title: str = ""
    articles: int = 0


@dataclass
class BuildStats:
    total: int = 0
    converted: int = 0
    skipped: int = 0
    failed: int = 0
    failures: list[dict] = field(default_factory=list)
    by_format: dict[str, int] = field(default_factory=dict)
    by_category: dict[str, int] = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# 格式识别
# --------------------------------------------------------------------------- #
def detect_format(path: Path) -> str:
    """按文件头判断真实容器格式，不看扩展名。"""
    try:
        with open(path, "rb") as fh:
            head = fh.read(16)
    except OSError:
        return "unreadable"
    if head[:8] == OLE2_MAGIC:
        return "ole2"
    if head[:2] == b"PK":
        return "docx"
    if head[:5] == b"{\\rtf":
        return "rtf"
    if head[:5].lstrip() == b"<?xml":
        return "xml"
    return "unknown"


# --------------------------------------------------------------------------- #
# 通道一：MarkItDown（标准 docx）
# --------------------------------------------------------------------------- #
_markitdown = None


def get_markitdown():
    """惰性导入 MarkItDown；缺失时给出可操作的错误。"""
    global _markitdown
    if _markitdown is None:
        try:
            from markitdown import MarkItDown
        except ImportError as exc:  # pragma: no cover - 环境问题
            raise RuntimeError(
                "未安装 MarkItDown。可用 D:\\APPs\\markitdown 的虚拟环境运行本脚本：\n"
                '  & "D:\\APPs\\markitdown\\.venv\\Scripts\\python.exe" scripts\\build_law_markdown.py'
            ) from exc
        _markitdown = MarkItDown()
    return _markitdown


def convert_with_markitdown(path: Path) -> str:
    md = get_markitdown()
    result = md.convert(str(path))
    return (result.text_content or "").strip()


# --------------------------------------------------------------------------- #
# 通道二：Word97 二进制（OLE2）提取
# --------------------------------------------------------------------------- #
def extract_ole2_text(path: Path) -> str:
    """从 Word97 二进制里取出正文文本。

    Word97 的正文以 UTF-16LE 存放在 ``WordDocument`` 流中；这里按流整体解码，
    再清理控制字符与域代码。实测在 D:\\Laws 的 3773 份 OLE2 文件上全部可取到正文。
    """
    try:
        import olefile
    except ImportError as exc:  # pragma: no cover - 环境问题
        raise RuntimeError("未安装 olefile，无法处理 Word97 格式：pip install olefile") from exc

    ole = olefile.OleFileIO(str(path))
    try:
        data = ole.openstream("WordDocument").read()
    finally:
        ole.close()

    text = data.decode("utf-16-le", errors="ignore")
    text = text.replace("\r", "\n")
    text = _HYPERLINK_RE.sub("", text)
    text = _CTRL_RE.sub("", text)
    return text.strip()


# --------------------------------------------------------------------------- #
# 通道三：RTF（部分 .docx 实为 RTF 文本）
# --------------------------------------------------------------------------- #
_RTF_HEX_RE = re.compile(r"\\'([0-9a-fA-F]{2})")
_RTF_CTRL_RE = re.compile(r"\\[a-zA-Z]+-?\d* ?")
_RTF_ESC_RE = re.compile(r"\\[\\{}]")
# 需要整组丢弃的头信息组：字体表、颜色表、样式表、图片等
_RTF_SKIP_GROUPS = (
    "fonttbl",
    "colortbl",
    "stylesheet",
    "info",
    "pict",
    "object",
    "header",
    "footer",
    "listtable",
    "listoverridetable",
    "rsidtbl",
    "generator",
    "themedata",
    "colorschememapping",
    "datastore",
    "latentstyles",
    "filetbl",
    "revtbl",
    "xmlnstbl",
    "operator",
    "company",
    "comment",
    "docvar",
)


def _drop_rtf_group(text: str, name: str) -> str:
    """删除以 ``{\\name`` 开头的整个平衡括号组。

    注意 RTF 里常写作 ``{\\stylesheet {\\qj ...}``，控制字后可能紧跟空格，
    因此用正则而不是单纯的字符串前缀匹配。
    """
    pattern = re.compile(r"\{\\" + re.escape(name) + r"(?![a-zA-Z])")
    while True:
        m = pattern.search(text)
        if not m:
            return text
        start = m.start()
        depth = 0
        end = len(text)
        for i in range(start, len(text)):
            if text[i] == "{":
                depth += 1
            elif text[i] == "}":
                depth -= 1
                if depth == 0:
                    end = i + 1
                    break
        text = text[:start] + text[end:]


def extract_rtf_text(path: Path) -> str:
    """粗解 RTF：还原 \\\\'hh 十六进制转义与 \\\\uN Unicode 转义。

    法规库里的 RTF 声明 ``\\ansicpg936``（GBK），中文多以 ``\\'d6\\'d0`` 形式存储，
    也有用 ``\\uNNNN?`` 的。这里把两类转义都还原成字节后再解码。

    编码判定顺序很重要：这类文件的中文字节是 GBK 编码，
    若先试 UTF-8 会因个别字节序列巧合而部分成功，导致出现「云?南?省?」这种断字。
    因此按声明里的 codepage 优先选 GBK。
    """
    raw = path.read_bytes()
    text = raw.decode("latin-1")

    # 从 \ansicpgNNN 读取真实代码页，决定解码顺序
    m_cp = re.search(r"\\ansicpg(\d+)", text[:2000])
    codepage = m_cp.group(1) if m_cp else "936"
    if codepage in ("936", "54936"):
        encodings = ("gbk", "gb18030", "utf-8")
    elif codepage == "65001":
        encodings = ("utf-8", "gbk", "gb18030")
    else:
        encodings = ("gb18030", "gbk", "utf-8")

    # 丢掉字体表、样式表等不承载正文的组
    for name in _RTF_SKIP_GROUPS:
        text = _drop_rtf_group(text, name)

    out = bytearray()
    i = 0
    n = len(text)
    while i < n:
        # \'hh —— 单个字节
        m = _RTF_HEX_RE.match(text, i)
        if m:
            out.append(int(m.group(1), 16))
            i = m.end()
            continue
        # \uNNNN? —— Unicode 码点。RTF 规定后面跟一个替代字符，
        # 但实际文件里可能连续跟多个（如 \u2014?），需吞掉紧随其后的非反斜杠字符，
        # 但不能越过 '\'，否则会吞掉下一个控制字。
        if text.startswith("\\u", i):
            m_u = re.match(r"\\u(-?\d+)([^\\{}]{0,2})", text[i:])
            if m_u:
                code = int(m_u.group(1))
                if code < 0:
                    code += 65536
                out.extend(chr(code).encode("utf-8"))
                i += m_u.end()
                continue
        if text[i] == "\\":
            m2 = _RTF_CTRL_RE.match(text, i)
            if m2:
                ctrl = m2.group(0).strip()
                if ctrl in ("\\par", "\\line", "\\row", "\\sect", "\\page"):
                    out.extend(b"\n")
                elif ctrl == "\\tab":
                    out.extend(b" ")
                i = m2.end()
                continue
            m3 = _RTF_ESC_RE.match(text, i)
            if m3:
                out.extend(m3.group(0)[1:2].encode("latin-1"))
                i = m3.end()
                continue
            i += 1
            continue
        ch = text[i]
        if ch in "{}":
            i += 1
            continue
        if ch in "\r\n":
            out.extend(b"\n")
            i += 1
            continue
        out.extend(ch.encode("latin-1", errors="ignore"))
        i += 1

    for enc in encodings:
        try:
            decoded = out.decode(enc)
        except UnicodeDecodeError:
            continue
        # 清除 \uNNNN 转义残留的替代字符标记：
        # 法规正文里几乎不会出现半角 '?'（疑问句用全角「？」），
        # 因此紧邻中文的孤立半角 '?' 一律视为转义残留。
        decoded = re.sub(r"(?<=[\u4e00-\u9fff（）、，。：；])[?]|[?](?=[\u4e00-\u9fff（）、，。：；])", "", decoded)
        return decoded
    return out.decode("gbk", errors="ignore")


# --------------------------------------------------------------------------- #
# 通道四：Word 2003 XML
# --------------------------------------------------------------------------- #
def extract_word_xml_text(path: Path) -> str:
    """从 Word 2003 XML 里取正文文字。"""
    import xml.etree.ElementTree as ET

    tree = ET.parse(str(path))
    parts: list[str] = []
    for node in tree.iter():
        if node.tag.endswith("}p") or node.tag.endswith("}row"):
            parts.append("\n")
        if node.tag.endswith("}t") and node.text:
            parts.append(node.text)
    return "".join(parts)


# --------------------------------------------------------------------------- #
# 文本清洗与结构化
# --------------------------------------------------------------------------- #
def clean_lines(text: str) -> list[str]:
    """拆行、去空白、丢掉文件头二进制噪声行与空行。"""
    out: list[str] = []
    for raw in text.splitlines():
        line = raw.replace("\u3000", " ").strip()
        line = re.sub(r"[ \t]+", " ", line)
        if not line:
            continue
        # 兼容「云?南?省?」这类字符间被插入分隔符的情况：
        # 若汉字与分隔符交替出现且汉字占多数，去掉分隔符
        hanzis = len(re.findall(r"[\u4e00-\u9fff]", line))
        if hanzis >= 4 and len(line) >= hanzis * 2 - 2:
            compact = re.sub(r"(?<=[\u4e00-\u9fff])[ \t?·]+(?=[\u4e00-\u9fff])", "", line)
            if compact != line:
                line = compact
        # 丢掉二进制解码产生的垃圾行
        if is_noise_line(line):
            continue
        out.append(line)
    return out


def trim_to_body(lines: list[str]) -> list[str]:
    """丢掉正文第一条之前的所有内容。

    部分 RTF/XML 转换会残留样式表、域代码、字符集表等头部垃圾，形态各异，
    逐个清理不可靠。法规文档的正文一定从「第X条」（个别从「第X章」）开始，
    因此直接用第一条条文作为正文起点最稳妥。
    """
    if not lines:
        return lines
    art_idx = None
    for i, line in enumerate(lines):
        if ARTICLE_HEAD_RE.match(line):
            art_idx = i
            break

    if art_idx is not None:
        # 只保留紧邻第一条的那一个章节标题（通常是「第一章 总则」）。
        # 若它是靠后的章节（如「第九章 附则」），说明那是目录残留，丢弃。
        prev = art_idx - 1
        if prev >= 0 and CHAPTER_HEAD_RE.match(lines[prev]) and lines[prev].startswith("第一章"):
            return lines[prev:]
        return lines[art_idx:]
    # 没有条文时（如「决定」类文档），退回按章节标题定位
    for i, line in enumerate(lines):
        if CHAPTER_HEAD_RE.match(line):
            return lines[i:]
    return lines


_VERSION_MARKERS = ("通过", "修正", "施行", "修订", "批准", "公布", "废止")
# 发文文号，如「高检发释字〔1998〕3号」
_DOC_NUMBER_RE = re.compile(r"〔\d{4}〕\d+号")


def pick_title(lines: list[str], fallback: str) -> str:
    """取正文开头的标题行作为法律全称，而不是用文件名。

    标题在原文里常被硬回车断成多行（尤其司法解释），例如::

        最高人民检察院
        关于"人民检察院发出《通知立案书》时……"问题的批复
        （1998年5月7日……通过）

    因此需要把「版本说明行」之前的若干行**拼接**成完整标题，
    否则索引里会出现 532 个「最高人民法院」这样的重名，导致法条查错。
    """
    # 先找到第一条「版本说明行」或文号行，作为标题结束边界。
    # 版本说明行以全角括号开头，如「（1998年5月7日……第二次会议通过）」，
    # 标题本身不会以括号开头，所以按首字符判断最稳妥。
    end = min(len(lines), 12)
    for i in range(end):
        line = lines[i]
        stripped = line.lstrip()
        if stripped.startswith(("（", "(")):
            end = i
            break
        if _DOC_NUMBER_RE.search(line):
            end = i
            break

    # 若边界行本身仍是标题的延续（以「关于」「实施」「的」等结尾），
    # 说明标题还没结束，继续向后扩展，直到遇到版本说明行或空行。
    while end < min(len(lines), 16):
        cur = lines[end - 1].lstrip("#").strip() if end > 0 else ""
        if cur.endswith(("关于", "实施", "的", "和", "与", "办法", "规定")) and end < len(lines):
            nxt = lines[end].lstrip()
            if nxt.startswith(("（", "(")) or _DOC_NUMBER_RE.search(lines[end]):
                break
            end += 1
        else:
            break

    title_parts: list[str] = []
    for line in lines[:end]:
        # MarkItDown 会把标题渲染成「# 标题」，去掉前缀的井号
        line = line.lstrip("#").strip()
        hanzis = len(re.findall(r"[\u4e00-\u9fff]", line))
        if hanzis < 2:
            continue
        if hanzis / max(len(line), 1) < 0.4:
            continue
        title_parts.append(line)

    if not title_parts:
        return fallback

    title = "".join(title_parts)
    # 拼接过长说明误把正文当成了标题，退回第一行
    if len(title) > 120:
        title = title_parts[0]
    title = title.strip("《》 ")

    # 兜底：少数文档标题前直接是「目录」或直接进入条文（标题被省略），
    # 此时正文开头不是法律名称。用文件名作为标题，并清掉「（通过稿）」这类后缀。
    if _is_not_a_title(title):
        return _clean_filename_title(fallback)
    return title


_NOT_TITLE_RE = re.compile(r"^(目\s*录|总\s*则|第[一二三四五六七八九十百千零〇两]+[编章节条])")


def _is_not_a_title(text: str) -> bool:
    """判断抽到的「标题」其实是目录/条文开头，而不是法律名称。"""
    if not text:
        return True
    if _NOT_TITLE_RE.match(text):
        return True
    # 含「为了」「制定本」「根据《」等措辞说明这是条文正文
    return any(k in text for k in ("为了", "制定本", "根据《")) and len(text) > 40


def _clean_filename_title(stem: str) -> str:
    """把文件名整理成标题：去掉「（通过稿）」「（修正）」「（失效）」等括注。"""
    name = re.sub(r"[（(](通过稿|送审稿|草案|修正|修订|失效|废止|第二次修正)[^）)]*[）)]", "", stem)
    return name.strip()


def looks_like_toc(lines: list[str]) -> bool:
    """目录行（例如「第一章 总则」重复出现一次）不应被当成章节标题。"""
    return any(line.replace(" ", "") in ("目录", "目 录") for line in lines[:8])


def skip_toc(lines: list[str]) -> int:
    """返回正文起始行号：跳过「目录」区块，定位到正文第一章。

    目录区块的特征是「目录」之后一串**连续**的章节/节标题（第一章、第二章、第一节……）。
    正文起点 = 这串连续章节行的下一行（正文第一章，紧随其后就是条文）。
    """
    if not looks_like_toc(lines):
        return 0

    # 找到「目录」所在行
    toc_at = 0
    for i, line in enumerate(lines[:8]):
        if line.replace(" ", "") in ("目录",):
            toc_at = i
            break

    # 从目录行往后走，连续章节行属于目录；遇到第一个非章节行即目录结束
    i = toc_at + 1
    saw_chapter = False
    while i < len(lines) and CHAPTER_OR_SECTION_RE.match(lines[i]):
        saw_chapter = True
        i += 1

    if not saw_chapter:
        return 0
    # i 现在指向目录之后的第一个非章节行，但它可能是正文第一章（章节行）
    # 因此正文起点就是「连续章节串」结束后紧接的那一行，即 i
    return i


def split_into_markdown(lines: list[str], title: str) -> tuple[str, int]:
    """把正文行重排成 Markdown：章节为 ``##``，条文为 ``###``。

    返回 (markdown 正文, 条文数)。目录区块会被跳过（它在正文里会重复出现）。
    """
    out: list[str] = []
    articles = 0
    start_idx = skip_toc(lines)
    pending: list[str] = []  # 当前条文的后续行
    first_body = ""          # 标题行内联的正文，用于去重

    def flush() -> None:
        nonlocal pending
        if pending:
            out.extend(pending)
            out.append("")
            pending = []

    for line in lines[start_idx:]:
        if CHAPTER_HEAD_RE.match(line):
            flush()
            out.append(f"## {line}")
            out.append("")
        elif ARTICLE_HEAD_RE.match(line):
            flush()
            articles += 1
            head = ARTICLE_HEAD_RE.match(line)
            inline = line[head.end():].strip()
            out.append(f"### {head.group(0).strip()}")
            first_body = inline
            pending = [inline] if inline else []
        else:
            # 部分转换结果会把「第一条 正文」和「正文」同时给出，去掉重复的正文行
            if first_body and line == first_body:
                first_body = ""
                continue
            pending.append(line)
    flush()
    return "\n".join(out).strip(), articles


def build_front_matter(
    *, title: str, category: str, src: Path, rel: Path, fmt: str, articles: int
) -> str:
    meta = {
        "title": title,
        "category": category,
        "source_file": rel.as_posix(),
        "source_format": fmt,
        "articles": articles,
        "converted_at": datetime.now().isoformat(timespec="seconds"),
    }
    return "---\n" + "\n".join(f"{k}: {v}" for k, v in meta.items()) + "\n---\n"


# --------------------------------------------------------------------------- #
# 单文件转换
# --------------------------------------------------------------------------- #
def convert_one(src: Path, root: Path) -> ConvertResult:
    fmt = detect_format(src)
    try:
        if fmt == "docx":
            text = convert_with_markitdown(src)
        elif fmt == "ole2":
            text = extract_ole2_text(src)
        elif fmt == "rtf":
            text = extract_rtf_text(src)
        elif fmt == "xml":
            text = extract_word_xml_text(src)
        elif fmt == "unreadable":
            return ConvertResult(src=src, ok=False, error="文件无法读取")
        else:
            return ConvertResult(src=src, ok=False, error=f"不识别的容器格式：{fmt}")

        lines = clean_lines(text)
        if not lines:
            return ConvertResult(src=src, ok=False, fmt=fmt, error="未提取到正文")

        title = pick_title(lines, src.stem)
        body_lines = trim_to_body(lines)
        body, articles = split_into_markdown(body_lines, title)
        if not body:
            return ConvertResult(src=src, ok=False, fmt=fmt, error="正文清洗后为空")
        return ConvertResult(src=src, ok=True, text=body, fmt=fmt, title=title, articles=articles)
    except Exception as exc:  # noqa: BLE001 - 单文件失败不应中断整批
        return ConvertResult(src=src, ok=False, fmt=fmt, error=f"{type(exc).__name__}: {exc}")


def file_signature(path: Path) -> dict:
    """用于断点续跑：源文件大小 + 修改时间。"""
    st = path.stat()
    return {"size": st.st_size, "mtime": int(st.st_mtime)}


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def build(
    src_root: Path,
    out_root: Path,
    *,
    only: str | None = None,
    limit: int | None = None,
    force: bool = False,
    verbose: bool = False,
) -> BuildStats:
    stats = BuildStats()
    index_path = out_root / "_index.json"
    old_index: dict = {}
    if index_path.exists():
        try:
            old_index = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            old_index = {}
    old_files: dict = old_index.get("files", {})

    files = sorted(src_root.rglob("*.docx"))
    if only:
        files = [f for f in files if only in f.relative_to(src_root).parts]
    stats.total = len(files) if limit is None else min(len(files), limit)
    if limit is not None:
        files = files[:limit]

    new_files: dict = {}
    started = time.monotonic()

    def flush_index() -> None:
        """把当前进度写盘，避免长时间任务中断后丢失索引。"""
        merged = dict(old_files)
        merged.update(new_files)
        index = {
            "generated_at": datetime.now().isoformat(timespec="seconds"),
            "source_root": str(src_root),
            "total": len(merged),
            "ok": sum(1 for v in merged.values() if v.get("ok")),
            "failed": sum(1 for v in merged.values() if not v.get("ok")),
            "files": merged,
        }
        out_root.mkdir(parents=True, exist_ok=True)
        tmp = index_path.with_suffix(".json.tmp")
        # 紧凑写出：19736 条记录用 indent=2 会多占约 3 MB，且该文件随仓库发布，
        # 紧凑格式对人工阅读的影响可以忽略（内容仍可用工具格式化查看）。
        tmp.write_text(
            json.dumps(index, ensure_ascii=False, separators=(",", ":")), encoding="utf-8"
        )
        tmp.replace(index_path)

    for i, src in enumerate(files, 1):
        rel = src.relative_to(src_root)
        category = rel.parts[0] if len(rel.parts) > 1 else ""
        dst = out_root / rel.with_suffix(".md")
        key = rel.as_posix()
        sig = file_signature(src)

        # 断点续跑：源文件没变且产物存在
        prev = old_files.get(key)
        if (
            not force
            and prev
            and prev.get("signature") == sig
            and prev.get("ok")
            and dst.exists()
        ):
            stats.skipped += 1
            new_files[key] = prev
            stats.by_format[prev.get("format", "?")] = (
                stats.by_format.get(prev.get("format", "?"), 0) + 1
            )
            stats.by_category[category] = stats.by_category.get(category, 0) + 1
            continue

        result = convert_one(src, src_root)
        entry = {
            "signature": sig,
            "format": result.fmt,
            "ok": result.ok,
            "title": result.title,
            "articles": result.articles,
            "category": category,
        }

        if result.ok:
            dst.parent.mkdir(parents=True, exist_ok=True)
            front = build_front_matter(
                title=result.title,
                category=category,
                src=src,
                rel=rel,
                fmt=result.fmt,
                articles=result.articles,
            )
            dst.write_text(front + "\n# " + result.title + "\n\n" + result.text + "\n", encoding="utf-8")
            entry["md"] = dst.relative_to(out_root).as_posix()
            stats.converted += 1
            stats.by_format[result.fmt] = stats.by_format.get(result.fmt, 0) + 1
            stats.by_category[category] = stats.by_category.get(category, 0) + 1
        else:
            entry["error"] = result.error
            stats.failed += 1
            stats.failures.append({"file": key, "format": result.fmt, "error": result.error})
            if verbose:
                print(f"  [失败] {key}: {result.error}", file=sys.stderr)

        new_files[key] = entry

        if verbose and i % 50 == 0:
            elapsed = time.monotonic() - started
            print(
                f"  {i}/{len(files)} 已转换={stats.converted} 跳过={stats.skipped} "
                f"失败={stats.failed} 用时={elapsed:.0f}s",
                file=sys.stderr,
            )

    # 写索引：统一走 flush_index（会合并历史条目，避免 --only 分批转换时丢失）
    flush_index()
    return stats


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass

    ap = argparse.ArgumentParser(description="把法规库 Word 文档转换为 Markdown")
    ap.add_argument("--src", default=r"D:\Laws", help="法规库根目录（只读，不会被修改）")
    ap.add_argument(
        "--out",
        required=True,
        help="Markdown 输出根目录（务必指向项目目录之外，例如 D:\\LawData\\lawdb；"
        "该目录可在多个应用间共用，再在后台「全局配置 → 法规库」填入同一路径）",
    )
    ap.add_argument("--only", default=None, help="只处理某个顶层子目录，例如 民法商法")
    ap.add_argument("--limit", type=int, default=None, help="最多处理多少个文件（试跑用）")
    ap.add_argument("--force", action="store_true", help="忽略断点，全部重新转换")
    ap.add_argument("--verbose", action="store_true", help="打印进度")
    args = ap.parse_args(argv)

    src_root = Path(args.src)
    out_root = Path(args.out)
    if not src_root.is_dir():
        print(f"错误：源目录不存在 {src_root}", file=sys.stderr)
        return 2

    print(f"源目录：{src_root}")
    print(f"输出目录：{out_root}")
    started = time.monotonic()
    stats = build(
        src_root,
        out_root,
        only=args.only,
        limit=args.limit,
        force=args.force,
        verbose=args.verbose,
    )
    elapsed = time.monotonic() - started

    print("\n" + "=" * 60)
    print(f"本次扫描：{stats.total} 份，用时 {elapsed:.1f}s")
    print(f"  新转换：{stats.converted}")
    print(f"  已跳过：{stats.skipped}（源文件未变）")
    print(f"  失败：  {stats.failed}")
    print(f"  按格式：{stats.by_format}")
    print(f"  按部门：{stats.by_category}")
    if stats.failures:
        print(f"\n失败明细（前 10 条，完整清单见 {out_root / '_index.json'}）：")
        for item in stats.failures[:10]:
            print(f"  - {item['file']}: {item['error'][:120]}")
    return 0 if stats.failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
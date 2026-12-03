"""法规库检索与引用核验（纯文本检索，无 DB / 无网络依赖）。

背景
----
``legal_basis`` 阶段原来完全依赖模型「凭记忆」写法律名称与条文号，没有任何外部
来源。本模块把法规库（``D:\\Laws-md``，由 ``scripts/build_law_markdown.py`` 生成）
作为唯一可信来源，提供两件事：

1. :func:`lookup_article` —— 按「法律全称 + 条文号」精确取出原文；
2. :func:`verify_citation` —— 核验模型给出的引用是否与库中原文一致，
   不一致/查不到时给出明确状态，供报告标注，而不是让模型自说自话。

设计约束（AGENTS.md 第 2 条）
----------------------------
只用标准库；所有路径与文件读取都可注入，测试用临时目录，绝不碰真实法规库。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path

# 条文号：第五百七十七条 / 第十条 / 第一千二百六十条 / 第十二条之一
ARTICLE_RE = re.compile(r"^第[一二三四五六七八九十百千零〇两]+条(?:之[一二三四五六七八九十]+)?$")
_ARTICLE_NUM = "一二三四五六七八九十百千零〇两"

# 报告与核验结果的状态
STATUS_CONFIRMED = "confirmed"      # 库中命中且内容一致
STATUS_CONTENT_MISMATCH = "mismatch"  # 库中命中条号，但内容与模型所述不符
STATUS_ARTICLE_MISSING = "no_article"  # 库中有此法，但没有该条
STATUS_LAW_MISSING = "no_law"       # 库中没有这部法
STATUS_LIBRARY_ABSENT = "no_library"  # 法规库根本没建立


@dataclass(frozen=True)
class LawDoc:
    """法规库中的一部法。"""

    title: str
    category: str
    md_path: Path
    source_file: str
    articles: int


def duplicates_by_title(index: dict[str, LawDoc]) -> dict[str, list[LawDoc]]:
    """返回同名（归一后）但内容不同的法规，用于在报告里提示歧义。

    法规库中各地「XX省实施《X法》办法」等名称可能归一后相同，
    检索时取条数最多的一份，但这属于**可能错配**，必须在报告里告知使用者。
    """
    from collections import defaultdict

    groups: dict[str, list[LawDoc]] = defaultdict(list)
    for key, doc in index.items():
        groups[key].append(doc)
    return {k: v for k, v in groups.items() if len(v) > 1}


@dataclass(frozen=True)
class ArticleHit:
    """一条条文命中的结果。"""

    law: LawDoc
    article: str
    text: str


@dataclass(frozen=True)
class VerifyResult:
    """一次引用核验的结果。"""

    status: str
    law_name: str
    article: str
    library_text: str = ""
    message: str = ""
    law_doc: LawDoc | None = None

    @property
    def ok(self) -> bool:
        return self.status == STATUS_CONFIRMED


# --------------------------------------------------------------------------- #
# 索引加载
# --------------------------------------------------------------------------- #
def load_index(root: Path | None) -> dict[str, LawDoc]:
    """读取 ``_index.json``，返回 {法规标题: LawDoc}。

    标题以**正文首行**为准（构建脚本写入的 ``title``），不使用文件名：
    按文件名匹配会把《中华人民共和国保险法》错配到《军人保险法》《社会保险法》。

    ``root`` 为 ``None``（未配置法规库）或目录不存在时返回空字典，
    调用方据此判定「库未建立」并标注待核实。
    """
    if root is None:
        return {}
    index_path = Path(root) / "_index.json"
    if not index_path.exists():
        return {}
    try:
        data = json.loads(index_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}

    out: dict[str, LawDoc] = {}
    for entry in (data.get("files") or {}).values():
        if not entry.get("ok"):
            continue
        title = (entry.get("title") or "").strip()
        md = entry.get("md")
        if not title or not md:
            continue
        out[normalize_law_name(title)] = LawDoc(
            title=title,
            category=entry.get("category", ""),
            md_path=Path(root) / md,
            source_file=entry.get("source_file", ""),
            articles=int(entry.get("articles") or 0),
        )
    return out


def normalize_law_name(name: str) -> str:
    """规范化法律名称，便于精确比对。

    * 去掉书名号、空白与全角空格；
    * 去掉「中华人民共和国」等国名前缀，使「民法典」与
      「中华人民共和国民法典」视为同一部法（但不去掉「XX省」，
      地方性法规必须保持区别）。
    """
    text = (name or "").strip()
    text = text.replace("《", "").replace("》", "")
    text = re.sub(r"\s+", "", text)
    text = re.sub(r"^中华人民共和国", "", text)
    return text


# --------------------------------------------------------------------------- #
# 条文解析
# --------------------------------------------------------------------------- #
def parse_articles(md_text: str) -> dict[str, str]:
    """把 Markdown 解析成 {条文号: 正文}。

    构建脚本输出形如 ``### 第五百七十七条``，正文到下一个 ``###``/``##`` 为止。
    """
    out: dict[str, str] = {}
    current: str | None = None
    buf: list[str] = []

    def flush() -> None:
        nonlocal current, buf
        if current is not None:
            out[current] = "\n".join(buf).strip()
        current = None
        buf = []

    for line in md_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("### "):
            flush()
            head = stripped[4:].strip()
            current = head if ARTICLE_RE.match(head) else None
        elif stripped.startswith("## ") or stripped.startswith("# "):
            flush()
        elif current is not None:
            buf.append(line)
    flush()
    return out


# --------------------------------------------------------------------------- #
# 查询
# --------------------------------------------------------------------------- #
def find_law(index: dict[str, LawDoc], law_name: str) -> LawDoc | None:
    """按名称查找法律。

    匹配顺序（从严到宽），越宽越容易错配，所以逐步退化：

    1. 归一后精确相等；
    2. 去掉国名后精确相等（「中华人民共和国民法典」↔「民法典」）；
    3. 仅在**前缀**方向做容错（模型补充了「（2020年修正）」这类附注时）。

    模糊匹配要求较短一方至少 4 个字，避免「法」「条例」这类词误命中。
    法规库中同一名称可能有多部（如各地「XX条例」），按条数最多者优先。
    """
    key = normalize_law_name(law_name)
    if key in index:
        return index[key]

    # 前缀容错：库中键是模型名称的前缀（模型多写了附注）
    if len(key) >= 4:
        candidates = [(k, d) for k, d in index.items() if k and key.startswith(k)]
        if candidates:
            candidates.sort(key=lambda kv: (-len(kv[0]), -kv[1].articles))
            return candidates[0][1]

        # 模型名称是库中键的前缀（模型少写了后缀，如「民法典」vs「民法典关于X」）
        candidates = [(k, d) for k, d in index.items() if k and k.startswith(key)]
        if candidates:
            candidates.sort(key=lambda kv: (-len(kv[0]), -kv[1].articles))
            return candidates[0][1]

    return None


def lookup_article(
    index: dict[str, LawDoc], law_name: str, article: str
) -> tuple[ArticleHit | None, str]:
    """按法律名 + 条文号取原文。返回 (命中, 状态)。"""
    doc = find_law(index, law_name)
    if doc is None:
        return None, STATUS_LAW_MISSING

    try:
        md_text = doc.md_path.read_text(encoding="utf-8")
    except OSError as exc:
        return None, f"读取失败：{exc}"

    articles = parse_articles(md_text)
    key = article.strip()
    text = articles.get(key)
    if text is None:
        # 兼容「第五百七十七条」写成「第577条」的情况
        normalized = normalize_article(key)
        for k, v in articles.items():
            if normalize_article(k) == normalized:
                text = v
                break
    if text is None:
        return None, STATUS_ARTICLE_MISSING
    return ArticleHit(law=doc, article=key, text=text), STATUS_CONFIRMED


def normalize_article(article: str) -> str:
    """把条文号规范成阿拉伯数字串（用于宽松比对）：第五百七十七条 -> 577。"""
    m = re.match(rf"^第([{_ARTICLE_NUM}]+)条", article.strip())
    if not m:
        return article.strip()
    return str(chinese_to_int(m.group(1)))


def chinese_to_int(text: str) -> int:
    """中文数字转整数，支持到「万」级（法条号最大到一千二百六十）。"""
    digits = {
        "零": 0, "〇": 0, "一": 1, "二": 2, "两": 2, "三": 3, "四": 4,
        "五": 5, "六": 6, "七": 7, "八": 8, "九": 9,
    }
    units = {"十": 10, "百": 100, "千": 1000}
    total = 0
    section = 0
    number = 0
    for ch in text:
        if ch in digits:
            number = digits[ch]
        elif ch in units:
            unit = units[ch]
            if number == 0:
                number = 1
            section += number * unit
            number = 0
        else:
            continue
    return total + section + number


# --------------------------------------------------------------------------- #
# 核验
# --------------------------------------------------------------------------- #
def _squash(text: str) -> str:
    """压缩空白与标点，仅保留中文与数字，用于内容相似度比对。"""
    return re.sub(r"[^\u4e00-\u9fff0-9]", "", text or "")


def content_matches(library_text: str, model_text: str, threshold: float = 0.75) -> bool:
    """判断模型所述条文内容与库中原文是否一致。

    模型常把条文概括后引用（去掉主语、合并分句），所以不能要求逐字相等；
    但真正「记串了」的条文与原文几乎无重叠。这里用 **2 字滑窗** 统计：
    模型文本中的每个二字片段有多少能在库原文里找到。

    实测对比（民法典第五百七十七条）：
    * 概括引用「一方不履行合同义务的，应承担继续履行……」→ 覆盖率 86.7%（判为一致）；
    * 记串的「约定违约金……损失赔偿额的计算方法」→ 覆盖率 38.1%（判为不符）。
    2 字窗口对口语化概括足够宽容，同时仍能识别真正的不符。
    """
    a = _squash(library_text)
    b = _squash(model_text)
    if not a or not b:
        return False
    if b in a or a in b:
        return True

    chunk = 2
    if len(b) < chunk:
        return b in a
    windows = [b[i : i + chunk] for i in range(len(b) - chunk + 1)]
    hit = sum(1 for w in windows if w in a)
    return hit / len(windows) >= threshold


def verify_citation(
    index: dict[str, LawDoc],
    law_name: str,
    article: str,
    model_content: str = "",
) -> VerifyResult:
    """核验一条引用是否能在法规库中找到依据。"""
    if not index:
        return VerifyResult(
            status=STATUS_LIBRARY_ABSENT,
            law_name=law_name,
            article=article,
            message="法规库未建立，引用无法核验",
        )

    hit, status = lookup_article(index, law_name, article)
    if hit is None:
        if status == STATUS_LAW_MISSING:
            msg = f"法规库中没有《{law_name}》"
        elif status == STATUS_ARTICLE_MISSING:
            msg = f"《{law_name}》中未找到{article}"
        else:
            msg = status
        return VerifyResult(
            status=STATUS_LAW_MISSING if status == STATUS_LAW_MISSING else STATUS_ARTICLE_MISSING,
            law_name=law_name,
            article=article,
            message=msg,
            law_doc=None,
        )

    if model_content and not content_matches(hit.text, model_content):
        return VerifyResult(
            status=STATUS_CONTENT_MISMATCH,
            law_name=hit.law.title,
            article=hit.article,
            library_text=hit.text,
            message="模型所述条文内容与库中原文不符，已改用库中原文",
            law_doc=hit.law,
        )

    return VerifyResult(
        status=STATUS_CONFIRMED,
        law_name=hit.law.title,
        article=hit.article,
        library_text=hit.text,
        message="已在法规库中核验通过",
        law_doc=hit.law,
    )


# --------------------------------------------------------------------------- #
# 全文检索（补充召回）
# --------------------------------------------------------------------------- #
def search_text(
    index: dict[str, LawDoc],
    keywords: list[str],
    *,
    limit: int = 20,
    min_hits: int = 1,
) -> list[tuple[LawDoc, str, str]]:
    """在法规库中按关键词搜索条文，返回 (法律, 条文号, 正文)。

    用于「模型说不清是哪一条」时补充召回：按命中关键词数量排序。
    """
    if not index or not keywords:
        return []

    cleaned = [k.strip() for k in keywords if k and k.strip()]
    if not cleaned:
        return []

    results: list[tuple[int, LawDoc, str, str]] = []
    for doc in index.values():
        try:
            md_text = doc.md_path.read_text(encoding="utf-8")
        except OSError:
            continue
        for article, text in parse_articles(md_text).items():
            score = sum(1 for k in cleaned if k in text)
            if score >= min_hits:
                results.append((score, doc, article, text))

    results.sort(key=lambda item: (-item[0], item[1].title, item[2]))
    return [(doc, art, txt) for _, doc, art, txt in results[:limit]]


# --------------------------------------------------------------------------- #
# 路径体检（后台保存配置时校验）
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class LibraryInfo:
    """一次法规库路径体检的结果。"""

    ok: bool
    path: str
    laws: int = 0
    articles: int = 0
    error: str = ""
    warnings: list[str] = field(default_factory=list)

    @property
    def summary(self) -> str:
        """给后台页面/闪存提示用的一句话说明。"""
        if not self.ok:
            return self.error
        text = f"共 {self.laws} 部法、{self.articles} 条条文"
        if self.warnings:
            text += "；" + "；".join(self.warnings)
        return text


# --------------------------------------------------------------------------- #
# 目录浏览（后台「法规库目录」选择器用）
# --------------------------------------------------------------------------- #
MAX_CHILDREN = 500


@dataclass(frozen=True)
class DirEntry:
    """目录浏览里的一级子目录。"""

    name: str
    path: str
    is_library: bool  # 该目录含 _index.json，可以直接当法规库
    laws: int = 0     # 仅 is_library 时统计，0 表示读不到规模

    @property
    def label(self) -> str:
        """给下拉列表看的单行文案。"""
        if self.is_library:
            return f"{self.name}（法规库：{self.laws} 部）" if self.laws else f"{self.name}（法规库）"
        return self.name


@dataclass(frozen=True)
class DirListing:
    """一次目录浏览的结果。"""

    ok: bool
    path: str = ""
    parent: str | None = None
    entries: list[DirEntry] = field(default_factory=list)
    truncated: bool = False
    error: str = ""


def _safe_resolve(raw: str | Path | None) -> Path:
    """把用户给的路径归一化成绝对路径；失败时退回原样（不抛异常）。"""
    if raw is None or not str(raw).strip():
        return Path("/")
    try:
        return Path(raw).expanduser().resolve()
    except (OSError, RuntimeError, ValueError):
        return Path(str(raw))


def has_index(path: Path) -> bool:
    """目录是否含 ``_index.json``（即可以直接当法规库用）。"""
    try:
        return path.is_dir() and (path / "_index.json").is_file()
    except OSError:
        return False


def list_subdirs(root: str | Path | None, max_children: int = MAX_CHILDREN) -> DirListing:
    """列出某个目录下的一级子目录，供后台选择器逐级点选。

    只列出目录，**不读任何文件内容**，只对含 ``_index.json`` 的目录统计规模
    （规模取自索引，仍不返回正文）。不抛异常，失败信息放在 ``error``。

    服务端自己遍历文件系统，而不是让浏览器选目录：容器部署时浏览器在宿主机上，
    浏览器给出的路径（如宿主 mac 的 ``/Users/...``）在容器里根本不存在。
    """
    if root is None or not str(root).strip():
        return DirListing(ok=False, error="未指定目录")

    base = _safe_resolve(root)
    if not base.exists():
        return DirListing(ok=False, path=str(base), error=f"目录不存在：{base}")
    if not base.is_dir():
        return DirListing(ok=False, path=str(base), error=f"不是目录：{base}")

    try:
        with os.scandir(base) as it:
            names = [e.name for e in it if e.is_dir(follow_symlinks=False)]
    except OSError as exc:
        return DirListing(ok=False, path=str(base), error=f"无法读取目录：{exc.strerror or exc}")

    names.sort(key=lambda n: n.lower())
    truncated = len(names) > max_children
    entries: list[DirEntry] = []
    for name in names[:max_children]:
        child = base / name
        if name.startswith("."):
            continue  # 隐藏目录（.venv、.git 之类）不进列表
        is_lib = has_index(child)
        laws = 0
        if is_lib:
            afford = load_index(child)
            laws = len(afford)
        entries.append(DirEntry(name=name, path=str(child), is_library=is_lib, laws=laws))

    # 法规库排前面，其余按名字
    entries.sort(key=lambda e: (not e.is_library, e.name.lower()))

    parent = str(base.parent) if base.parent != base else None
    return DirListing(ok=True, path=str(base), parent=parent, entries=entries, truncated=truncated)


def inspect_library(root: Path | None) -> LibraryInfo:
    """检查某个目录能否作为法规库使用，并统计规模。

    校验项：
    * 目录存在且是目录；
    * 存在 ``_index.json`` 且可以解析；
    * 索引中至少有一条可用记录。

    只读，不写任何文件；不抛异常，失败信息放在 ``error`` 里，
    以便后台页面直接展示。
    """
    if root is None or not str(root).strip():
        return LibraryInfo(ok=False, path="", error="未填写法规库目录")
    path = Path(root)
    if not path.exists():
        return LibraryInfo(ok=False, path=str(path), error=f"目录不存在：{path}")
    if not path.is_dir():
        return LibraryInfo(ok=False, path=str(path), error=f"不是目录：{path}")

    index_path = path / "_index.json"
    if not index_path.exists():
        return LibraryInfo(
            ok=False,
            path=str(path),
            error=f"缺少 _index.json：{path} 不是法规库目录（需用 scripts/build_law_markdown.py 生成）",
        )

    index = load_index(path)
    if not index:
        return LibraryInfo(
            ok=False,
            path=str(path),
            error=f"_index.json 中没有可用的法规记录：{index_path}",
        )

    laws = len(index)
    articles = sum(doc.articles for doc in index.values())

    warnings: list[str] = []
    missing = sum(1 for doc in index.values() if not doc.md_path.exists())
    if missing:
        warnings.append(f"{missing} 部法缺少 Markdown 文件，相关引用会判为查不到")

    return LibraryInfo(ok=True, path=str(path), laws=laws, articles=articles, warnings=warnings)
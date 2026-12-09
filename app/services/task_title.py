"""任务标题推导（纯函数，无 DB / 网络依赖，见 AGENTS.md 第 2 条）。

提交页的「案件名称」是可选的。留空时按**第一个附件的文件名**命名：
结果列表里一排「分析任务 #12 / #13 / #14」只能逐个点开才知道是哪个案子，
而文件名本身就是用户认得的东西（`起诉状.docx` → `起诉状`）。

多文件任务要**一眼看得出来**。份数不写进标题字符串，而是单独成一个徽标
（`起诉状` + 徽标 `3 份`）：标题列是单行省略，塞在标题尾巴上的「等3份」
会随名字长短被省略号吃掉，而徽标是块状元素，永远不会被截掉。

规则（与展开的用户可见文案同步维护）：
* 去掉扩展名——标题不是文件名，「.docx」对辨认案件没有帮助；
* 去掉「_2」「(3)」这类重复下载/重名后缀，但保留真实的序号
  （`证据一`、`2024年合同` 不动）；
* 自动命名时超长名收成「前 20 字…」，给徽标留出横向空间；
  用户手填的案件名称原样保留；
* 取不出有效名字时返回空串，由调用方退到「分析任务 #编号」。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

TITLE_MAX = 200
# 自动命名时基础名最多留多少字。标题列是弹性列，名字越长徽标越容易被挤到不可见，
# 20 字在 1440 宽的屏上大约占半列，徽标仍完整可见。
AUTO_BASE_MAX = 20
ELLIPSIS = "…"
# 够多时徽标显示「10+ 份」——徽标是提示"这是多文件"，不需要精确到个位
COUNT_BADGE_CAP = 10

# 重复名后缀：`起诉状_2` / `起诉状(3)` / `起诉状（2）`。
# 只认数字，`证据一`、`合同-终稿` 这类真实编号不能动。
_DUP_SUFFIX = re.compile(r"\s*[_\-(（]\s*\d{1,3}\s*[)）]?$")


@dataclass(frozen=True)
class TitleParts:
    """标题的两个独立可见部分：名字 + 份数徽标。

    ``derive_title`` 只返回 ``text``（入库用）；页面渲染用 :func:`title_parts`
    把份数拆出来，由模板画成徽标。
    """

    text: str
    base: str = ""
    count: int = 0

    @property
    def count_badge(self) -> str:
        """徽标文字；单文件返回空串（不画徽标）。"""
        if self.count <= 1:
            return ""
        if self.count >= COUNT_BADGE_CAP:
            return f"{COUNT_BADGE_CAP}+ 份"
        return f"{self.count} 份"


def filename_to_title(filename: str | None) -> str:
    """附件名 → 基础标题（不含「等 N 份」）。取不出名字返回空串。"""
    stem = Path(filename or "").name.strip()
    # Path.stem 只去掉最后一段扩展名：`合同.final.docx` → `合同.final`
    if stem.endswith("."):
        stem = stem[:-1]
    stem = Path(stem).stem if Path(stem).suffix else stem
    stem = _DUP_SUFFIX.sub("", stem).strip()
    return stem[:TITLE_MAX]


def shorten_for_auto_title(base: str) -> str:
    """自动命名的超长基础名收成 `前 20 字…`。

    只在**自动命名**（用户没填案件名称）时调用：手填的案号是用户写下的原文，
    擅自截断他填的东西不行。
    """
    if len(base) <= AUTO_BASE_MAX:
        return base
    return base[:AUTO_BASE_MAX].rstrip() + ELLIPSIS


def title_parts(user_title: str | None, filenames: list[str] | None) -> TitleParts:
    """拆出「名字」与「份数」，供页面分别渲染（份数画成徽标）。

    * 用户填了名称：``base`` 就是它，``count=0``——案号后面不需要份数徽标，
      附件列本来就逐条列着文件；
    * 留空：``base`` 取第一个附件名，``count`` 为实际份数（≥2 才画徽标）。
    """
    typed = (user_title or "").strip()
    if typed:
        return TitleParts(text=typed[:TITLE_MAX], base=typed[:TITLE_MAX], count=0)
    names = [n for n in (filenames or []) if (n or "").strip()]
    if not names:
        return TitleParts(text="")
    base = shorten_for_auto_title(filename_to_title(names[0]))
    return TitleParts(text=base[:TITLE_MAX], base=base, count=len(names))


def derive_title(user_title: str | None, filenames: list[str] | None) -> str:
    """入库用的标题文本（**可能为空串**，调用方负责退到编号）。

    优先级：用户填写 → 第一个附件名（超长收成「前 20 字…」）→ 空串。

    **份数不进这个字符串**：它由 ``TitleParts.count_badge`` 单独渲染成徽标。
    旧实现把「等 N 份」拼在标题尾部，名字一长就被列表列的省略号切掉，
    等于没标；徽标是独立的块，不会被截。
    """
    return title_parts(user_title, filenames).text


def count_badge(title: str | None, filenames: list[str] | None) -> str:
    """给**已有标题**补份数徽标文字；单文件或用户手填名称时返回空串。

    列表页拿到的是库里的标题与附件列表，用它反推徽标：
    只有标题确实等于「按首个附件名自动推导的结果」时才画徽标——
    用户手填的规范案号不该挂个「3 份」，附件列本来也逐条列着文件。
    """
    names = [n for n in (filenames or []) if (n or "").strip()]
    if len(names) <= 1:
        return ""
    if (title or "").strip() != derive_title("", names):
        return ""
    return TitleParts(text="", base="", count=len(names)).count_badge


def truncate_title(title: str | None) -> str:
    """入库前的统一截断：``Task.title`` 是 ``String(200)``，超长要在这里收住，
    不能指望 SQLite 报错（它不报，只会在别的库上炸）。"""
    return (title or "").strip()[:TITLE_MAX]
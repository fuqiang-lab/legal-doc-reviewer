"""法规库检索自检：验证索引规模、标题唯一性、常见法条能否精确命中。

用法：
    python scripts/check_law_index.py
    python scripts/check_law_index.py --law 中华人民共和国民法典 --article 第五百七十七条
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app import settings  # noqa: E402
from app.services import law_index as li  # noqa: E402

# 抽查清单：(法律名, 条号, 期望出现在原文里的关键词)
SPOT_CHECKS = [
    ("中华人民共和国民法典", "第五百七十七条", "违约责任"),
    ("中华人民共和国民法典", "第一千二百六十条", "施行"),
    ("中华人民共和国民法典", "第一百四十三条", "民事法律行为"),
    ("中华人民共和国民法典", "第四百六十五条", "合同"),
    ("中华人民共和国保险法", "第一条", "保险活动"),
    ("中华人民共和国公司法", "第一条", "公司"),
    ("中华人民共和国民事诉讼法", "第一条", ""),
    ("中华人民共和国刑法", "第一条", ""),
    ("中华人民共和国劳动合同法", "第一条", ""),
    ("中华人民共和国行政处罚法", "第一条", ""),
]


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
        except (AttributeError, ValueError):
            pass

    ap = argparse.ArgumentParser(description="法规库检索自检")
    ap.add_argument("--dir", default=None, help="法规 Markdown 目录，默认取 settings.law_md_dir()")
    ap.add_argument("--law", default=None, help="只查这一部法")
    ap.add_argument("--article", default=None, help="查询的条文号")
    args = ap.parse_args(argv)

    root = Path(args.dir) if args.dir else settings.law_md_dir()
    print(f"法规库目录：{root}")
    if not root.exists():
        print("错误：目录不存在，请先运行 scripts/build_law_markdown.py", file=sys.stderr)
        return 2

    index = li.load_index(root)
    if not index:
        print("错误：索引为空，请先运行 scripts/build_law_markdown.py", file=sys.stderr)
        return 2

    total_articles = sum(d.articles for d in index.values())
    print(f"已索引：{len(index)} 部法，约 {total_articles} 条条文")

    dups = li.duplicates_by_title(index)
    print(f"同名（归一后）分组：{len(dups)} 组")
    if dups:
        for name, docs in list(dups.items())[:5]:
            titles = "、".join(d.title[:24] for d in docs[:3])
            print(f"  - {name}: {len(docs)} 份，如 {titles}")

    if args.law:
        article = args.article or "第一条"
        result = li.verify_citation(index, args.law, article)
        print(f"\n查询《{args.law}》{article}")
        print(f"  状态：{result.status}")
        print(f"  说明：{result.message}")
        if result.law_doc:
            print(f"  来源：{result.law_doc.source_file}")
        if result.library_text:
            print(f"  原文：{result.library_text[:300]}")
        return 0 if result.ok else 1

    print("\n---- 抽查 ----")
    failed = 0
    for law, article, keyword in SPOT_CHECKS:
        result = li.verify_citation(index, law, article)
        ok = result.ok and (not keyword or keyword in result.library_text)
        mark = "[OK  ]" if ok else "[FAIL]"
        print(f"{mark} {law} {article}  ->  {result.status}")
        if not ok:
            failed += 1
            print(f"         {result.message}")
        elif keyword:
            print(f"         {result.library_text[:60]}")

    print(f"\n抽查 {len(SPOT_CHECKS)} 项，失败 {failed} 项")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())
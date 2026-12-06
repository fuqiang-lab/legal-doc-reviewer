"""全局路径与常量。

数据目录可用环境变量 ``LDR_DATA_DIR`` 覆盖（测试用 conftest 指向 tmp_path，
保证测试绝不触碰真实 data/）。所有路径都是"挂载时求值"，不要在模块级缓存成常量之后再改环境变量。
"""

from __future__ import annotations

import os
from pathlib import Path

APP_NAME = "legal-doc-reviewer"
APP_TITLE = "法律文档分析系统"
VERSION = "0.1.0"

# 项目根目录（本文件在 app/ 下）
BASE_DIR = Path(__file__).resolve().parent.parent

HOST = "0.0.0.0"
PORT = 8030

# 依赖声明集中在 pyproject.toml，这里只做 check 用的"必须能导入"清单
REQUIRED_MODULES = [
    ("fastapi", "fastapi"),
    ("uvicorn", "uvicorn"),
    ("sqlalchemy", "sqlalchemy"),
    ("jinja2", "jinja2"),
    ("httpx", "httpx"),
    ("pymupdf", "pymupdf"),  # 注意：用 import pymupdf，不用已弃用的 fitz
    ("docx", "python-docx"),
    ("PIL", "pillow"),
    ("multipart", "python-multipart"),
    ("cryptography", "cryptography"),
]

# LibreOffice 可执行文件候选名（Windows/Linux 通用）
SOFFICE_NAMES = ("soffice", "soffice.exe")

SOFFICE_MISSING_HINT = (
    "缺少 LibreOffice，无法解析 .doc；"
    "Windows 可执行 winget install --id TheDocumentFoundation.LibreOffice -e"
)


def data_dir() -> Path:
    """数据根目录，每次调用重新读取环境变量。"""
    raw = os.environ.get("LDR_DATA_DIR")
    return Path(raw).expanduser().resolve() if raw else (BASE_DIR / "data")


def db_path() -> Path:
    return data_dir() / "app.db"


def attachments_dir() -> Path:
    return data_dir() / "attachments"


def temp_dir() -> Path:
    return data_dir() / "temp"


def encryption_key_path() -> Path:
    return data_dir() / ".encryption_key"


def ensure_dirs() -> None:
    """创建所有运行期目录（幂等）。"""
    for p in (data_dir(), attachments_dir(), temp_dir()):
        p.mkdir(parents=True, exist_ok=True)


def db_url() -> str:
    return f"sqlite:///{db_path().as_posix()}"


def law_dir_shortcuts() -> list[tuple[str, str]]:
    """后台「法规库目录」选择器里的快捷入口：(显示名, 路径)。

    路径一律是**服务端进程可见**的路径——容器部署时用户浏览器在宿主机上，
    浏览器选出来的路径服务端读不到，所以目录浏览必须由服务端自己做。

    可用 ``LDR_LAW_DIR_SHORTCUTS`` 覆盖，格式 ``名称=路径;名称=路径``；设置为空串
    表示不要任何快捷入口。默认值面向容器（``/lawdb`` 是 compose 里的挂载点）
    与 macOS 宿主两种部署方式。
    """
    raw = os.environ.get("LDR_LAW_DIR_SHORTCUTS")
    if raw is not None:
        items: list[tuple[str, str]] = []
        for chunk in raw.split(";"):
            name, _, path = chunk.partition("=")
            name, path = name.strip(), path.strip()
            if name and path:
                items.append((name, path))
        return items

    return [("容器挂载点 /lawdb", "/lawdb"), ("macOS 宿主法规库", "/Users/fuqiang/lawdb")]


def law_md_dir() -> Path | None:
    """环境变量 ``LDR_LAW_MD_DIR`` 指定的法规库目录（**兜底**，不是优先）。

    法规库是**多个应用共用的外部资源**，不随本项目发布，路径在后台「全局配置」
    里设置并存入数据库，因此:

    * 后台配置了目录时**以配置为准**（界面里选的东西必须真的生效）；
    * 配置为空时才用这个环境变量，方便容器/CI 指定而不用改数据库；
    * 两者都为空返回 ``None`` —— 检索一律判为「库未建立」，报告中的引用全部
      标「待核实」，不会把未核验的引用当已确认。

    调用方按「数据库优先、环境变量兜底」组合这两个来源：
    ``app.services.pipeline``（分析时）与 ``app.routes.admin``（设置页与提示语）。

    本函数只做路径解析，不检查目录是否存在；存在性由 ``law_index.load_index``
    判断（它读不到索引就返回空字典）。
    """
    raw = os.environ.get("LDR_LAW_MD_DIR")
    if raw and raw.strip():
        return Path(raw.strip()).expanduser()
    return None
"""环境探测（供 /health 与 ``run.py check`` 共用，避免循环导入）。"""

from __future__ import annotations

import importlib
import shutil
from typing import Any

from app.settings import REQUIRED_MODULES, SOFFICE_NAMES


def find_soffice() -> str | None:
    for name in SOFFICE_NAMES:
        path = shutil.which(name)
        if path:
            return path
    from pathlib import Path

    for candidate in (
        Path(r"C:\Program Files\LibreOffice\program\soffice.exe"),
        Path(r"C:\Program Files (x86)\LibreOffice\program\soffice.exe"),
    ):
        if candidate.exists():
            return str(candidate)
    return None


def probe_dependencies() -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for module, label in REQUIRED_MODULES:
        try:
            importlib.import_module(module)
            out.append({"module": label, "ok": True, "error": None})
        except Exception as exc:  # noqa: BLE001 - 自检需要报告任何导入异常
            out.append({"module": label, "ok": False, "error": f"{type(exc).__name__}: {exc}"})
    return out
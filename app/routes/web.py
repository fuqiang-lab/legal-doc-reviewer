"""通用 Web 支撑：模板渲染环境、flash 消息、CSRF、限流、文件落盘。"""

from __future__ import annotations

import html
import secrets
import threading
import time
from pathlib import Path

from fastapi import Request
from fastapi.responses import HTMLResponse
from jinja2 import Environment, FileSystemLoader, select_autoescape

from app import settings
from app.routes import TEMPLATES_DIR

_env: Environment | None = None
CSRF_COOKIE = "ldr_csrf"


def templates() -> Environment:
    global _env
    if _env is None:
        _env = Environment(
            loader=FileSystemLoader(str(TEMPLATES_DIR)),
            autoescape=select_autoescape(["html", "xml"]),
            trim_blocks=True,
            lstrip_blocks=True,
        )
        _env.filters["human_size"] = human_size
        _env.filters["short_dt"] = short_dt
    return _env


def human_size(num: int | None) -> str:
    if not num:
        return "0 B"
    value = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} GB"


def short_dt(value) -> str:
    if not value:
        return "—"
    return value.strftime("%Y-%m-%d %H:%M:%S")


def render(request: Request, name: str, status_code: int = 200, **context) -> HTMLResponse:
    context.setdefault("request", request)
    context.setdefault("csrf_token", ensure_csrf(request))
    context.setdefault("app_title", settings.APP_TITLE)
    context.setdefault("version", settings.VERSION)
    # 只有模板没显式传 flash 时才弹出 Cookie 里的一次性消息
    if "flash" not in context:
        context["flash"] = pop_flash(request)
    html_text = templates().get_template(name).render(**context)
    response = HTMLResponse(html_text, status_code=status_code)
    if CSRF_COOKIE not in request.cookies:
        response.set_cookie(CSRF_COOKIE, context["csrf_token"], samesite="lax", max_age=86400)
    return response


# --------------------------------------------------------------------------- #
# flash（基于签名的短消息 Cookie，避免引入 session 中间件）
# --------------------------------------------------------------------------- #
_FLASH_COOKIE = "ldr_flash"


def add_flash(response, message: str, level: str = "info") -> None:
    from urllib.parse import quote

    payload = quote(f"{level}|{message}", safe="")
    response.set_cookie(_FLASH_COOKIE, payload, max_age=60, samesite="lax")


def pop_flash(request: Request) -> list[dict[str, str]]:
    from urllib.parse import unquote

    raw = request.cookies.get(_FLASH_COOKIE)
    if not raw:
        return []
    text = unquote(raw)
    level, _, msg = text.partition("|")
    return [{"level": level or "info", "message": msg}]


# --------------------------------------------------------------------------- #
# CSRF
# --------------------------------------------------------------------------- #
def ensure_csrf(request: Request) -> str:
    token = request.cookies.get(CSRF_COOKIE)
    return token or secrets.token_urlsafe(24)


def check_csrf(request: Request, token: str | None) -> bool:
    expected = request.cookies.get(CSRF_COOKIE)
    if not expected:
        return False
    return secrets.compare_digest(expected, token or "")


# --------------------------------------------------------------------------- #
# 简易 IP 限流（内存计数，重启即清空；局域网场景足够）
# --------------------------------------------------------------------------- #
class RateLimiter:
    def __init__(self, limit: int, window: float) -> None:
        self.limit = limit
        self.window = window
        self._hits: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str, now: float | None = None) -> tuple[bool, int]:
        current = time.time() if now is None else now
        with self._lock:
            stamps = [t for t in self._hits.get(key, []) if current - t < self.window]
            if len(stamps) >= self.limit:
                self._hits[key] = stamps
                return False, 0
            stamps.append(current)
            self._hits[key] = stamps
            return True, self.limit - len(stamps)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


submit_limiter = RateLimiter(limit=10, window=60.0)


def client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


# --------------------------------------------------------------------------- #
# 上传落盘
# --------------------------------------------------------------------------- #
def safe_filename(name: str) -> str:
    """只保留安全字符，防止路径穿越；保留中文（法律文书文件名常用中文）。"""
    name = Path(name or "未命名").name
    cleaned = "".join(
        ch for ch in name if ch.isalnum() or ch in "._-（）()【】[] 　" or "\u4e00" <= ch <= "\u9fff"
    ).strip()
    cleaned = cleaned or "未命名"
    return cleaned[:180]


def attachment_path(task_id: int, filename: str) -> Path:
    directory = settings.attachments_dir() / str(task_id)
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / safe_filename(filename)
    if target.exists():
        stem, suffix = target.stem, target.suffix
        n = 2
        while True:
            candidate = directory / f"{stem}_{n}{suffix}"
            if not candidate.exists():
                return candidate
            n += 1
    return target


def escape(text: str) -> str:
    return html.escape(text or "")
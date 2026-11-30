"""后台单口令认证 + Session。

设计（方案 2 第 4 条）：

* 提交页 / 结果页**免登录**（局域网内同事直接用）；
* 后台配置页（`/admin/*`）需要**单口令**，登录一次后靠签名 Cookie 维持会话；
* 口令**首次启动随机生成并打印到终端日志**，同时存 ``data/.admin_password``
  （仅本机可读，已 gitignore），也可用环境变量 ``LDR_ADMIN_PASSWORD`` 覆盖。

不新增任何硬编码口令（项目红线）。
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from pathlib import Path

from fastapi import Request
from fastapi.responses import RedirectResponse

from app import settings

COOKIE_NAME = "ldr_admin"
SESSION_MAX_AGE = 12 * 3600  # 12 小时
PASSWORD_FILENAME = ".admin_password"
ITERATIONS = 200_000


# --------------------------------------------------------------------------- #
# 口令存储
# --------------------------------------------------------------------------- #
def password_path() -> Path:
    return settings.data_dir() / PASSWORD_FILENAME


def _generate_password() -> str:
    # 可读但足够强的口令：4 组 4 位
    alphabet = "abcdefghijkmnpqrstuvwxyz23456789"
    groups = ["".join(secrets.choice(alphabet) for _ in range(4)) for _ in range(4)]
    return "-".join(groups)


def admin_password() -> str:
    """读取（必要时生成）后台口令。"""
    env = os.environ.get("LDR_ADMIN_PASSWORD")
    if env:
        return env
    path = password_path()
    if path.exists():
        text = path.read_text(encoding="utf-8").strip()
        if text:
            return text
    settings.ensure_dirs()
    pwd = _generate_password()
    path.write_text(pwd, encoding="utf-8")
    try:
        if os.name != "nt":
            path.chmod(0o600)
    except OSError:
        pass
    print("=" * 60)
    print("  后台口令已生成（只显示这一次，之后请查看 data/.admin_password）")
    print(f"  后台登录口令：{pwd}")
    print("=" * 60)
    return pwd


def password_fingerprint() -> str:
    """用口令派生签名密钥，改口令后旧会话自动失效。"""
    return hashlib.sha256(("ldr-session:" + admin_password()).encode("utf-8")).hexdigest()


def verify_password(candidate: str) -> bool:
    expected = admin_password()
    return hmac.compare_digest(candidate or "", expected)


# --------------------------------------------------------------------------- #
# 简易签名令牌（HMAC + 过期时间），无需额外依赖
# --------------------------------------------------------------------------- #
def make_token(now: float | None = None) -> str:
    issued = int(now if now is not None else time.time())
    nonce = secrets.token_hex(8)
    payload = f"{issued}.{nonce}"
    sig = hmac.new(password_fingerprint().encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f"{payload}.{sig}"


def verify_token(token: str, now: float | None = None) -> bool:
    if not token:
        return False
    parts = token.split(".")
    if len(parts) != 3:
        return False
    issued_txt, nonce, sig = parts
    try:
        issued = int(issued_txt)
    except ValueError:
        return False
    payload = f"{issued_txt}.{nonce}"
    expected = hmac.new(password_fingerprint().encode(), payload.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(sig, expected):
        return False
    current = time.time() if now is None else now
    return (current - issued) <= SESSION_MAX_AGE


def is_authenticated(request: Request) -> bool:
    return verify_token(request.cookies.get(COOKIE_NAME, ""))


def require_admin(request: Request) -> RedirectResponse | None:
    """未登录返回 302 响应，调用方直接返回它。"""
    if is_authenticated(request):
        return None
    return RedirectResponse(url="/admin/login", status_code=303)


def set_session_cookie(response, token: str) -> None:
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=SESSION_MAX_AGE,
        httponly=True,
        samesite="lax",
    )


def clear_session_cookie(response) -> None:
    response.delete_cookie(COOKIE_NAME)
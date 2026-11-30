"""API Key 加密（Fernet）。

密钥文件 ``data/.encryption_key``：
* 首次使用时自动生成，权限尽力收紧（POSIX 0600 / Windows 仅当前用户）；
* **必须随数据库一起迁移**，换机器不复制该文件则旧 Key 无法解密（README 已写明）；
* 已在 ``.gitignore`` 中排除，绝不入库。
"""

from __future__ import annotations

import os
import secrets
import stat
from pathlib import Path

from app import settings

KEY_FILENAME = ".encryption_key"
ENTER_PREFIX = "enc::"


class CryptoError(RuntimeError):
    """加解密失败（密钥缺失/损坏/密文不是本机生成的）。"""


def _harden_permissions(path: Path) -> None:
    try:
        if os.name == "nt":
            import subprocess

            user = os.environ.get("USERNAME", "")
            if not user:
                return
            subprocess.run(
                ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
                capture_output=True,
                timeout=15,
                check=False,
            )
        else:
            path.chmod(stat.S_IRUSR | stat.S_IWUSR)
    except Exception:  # noqa: BLE001 - 权限收紧失败不能阻断启动
        pass


def key_path() -> Path:
    return settings.data_dir() / KEY_FILENAME


def _load_or_create_key(create: bool) -> bytes | None:
    """读取或生成 Fernet 密钥。

    密钥格式必须是 `base64.urlsafe_b64encode(32 字节)`；早期版本用 ``token_urlsafe(32)``
    生成过非规范密钥，这里对已有文件做一次规范归一（内容等价可复现）。
    """
    from cryptography.fernet import Fernet

    path = key_path()
    if path.exists():
        data = path.read_bytes().strip()
        if not data:
            raise CryptoError(f"密钥文件为空：{path}")
        try:
            Fernet(data)  # 规范化校验
            return data
        except (ValueError, TypeError) as exc:
            # 非常规格式：用原内容做 sha256 派生成合法 Fernet 密钥，保证同一文件派生出同一密钥
            import base64
            import hashlib

            derived = base64.urlsafe_b64encode(hashlib.sha256(data).digest())
            path.write_bytes(derived)
            _harden_permissions(path)
            return derived
    if not create:
        return None
    settings.ensure_dirs()
    key = Fernet.generate_key()
    path.write_bytes(key)
    _harden_permissions(path)
    return key


def encrypt(plaintext: str) -> str:
    """加密敏感字符串；空串原样返回（表示"未配置"）。"""
    if not plaintext:
        return ""
    from cryptography.fernet import Fernet, InvalidToken  # 延迟导入，避免无 cryptography 时整站不可用

    key = _load_or_create_key(create=True)
    assert key is not None
    try:
        f = Fernet(key)
    except (ValueError, InvalidToken) as exc:
        raise CryptoError(f"密钥无效，无法加密：{exc}") from exc
    return ENTER_PREFIX + f.encrypt(plaintext.encode("utf-8")).decode("ascii")


def decrypt(token: str) -> str:
    """解密；未配置返回空串；密钥不匹配抛 :class:`CryptoError`。"""
    if not token:
        return ""
    from cryptography.fernet import Fernet, InvalidToken

    raw = token[len(ENTER_PREFIX) :] if token.startswith(ENTER_PREFIX) else token
    key = _load_or_create_key(create=False)
    if key is None:
        raise CryptoError(
            f"缺少密钥文件 {key_path()}，无法解密已保存的 API Key；"
            "跨机器迁移时必须同时复制该文件"
        )
    try:
        return Fernet(key).decrypt(raw.encode("ascii")).decode("utf-8")
    except InvalidToken as exc:
        raise CryptoError(
            "API Key 解密失败：密文与当前 data/.encryption_key 不匹配，请重新填写 API Key"
        ) from exc


def mask_key(plaintext: str) -> str:
    """后台回显用掩码，永不返回明文。"""
    if not plaintext:
        return "（未配置）"
    if len(plaintext) <= 8:
        return "*" * len(plaintext)
    return f"{plaintext[:4]}{'*' * 8}{plaintext[-4:]}"


def ensure_key_file() -> Path:
    """确保密钥文件存在（部署自检/首次启动调用），返回路径。"""
    _load_or_create_key(create=True)
    return key_path()


def is_encrypted(value: str) -> bool:
    return value.startswith(ENTER_PREFIX)
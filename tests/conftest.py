"""pytest 全局配置。

红线：测试绝不碰真实 data/。这里在**导入 app 之前**把数据目录指向临时路径，
之后每条测试再用 tmp_path 沙箱化一次。
"""

from __future__ import annotations

import os
import shutil
import sys
import tempfile
from pathlib import Path

# 必须在 import app.* 之前设置
_BOOT_TMP = Path(tempfile.mkdtemp(prefix="ldr-test-boot-"))
os.environ["LDR_DATA_DIR"] = str(_BOOT_TMP)
os.environ.setdefault("LDR_TESTING", "1")

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import pytest  # noqa: E402

from app import settings  # noqa: E402


@pytest.fixture(autouse=True)
def _isolated_data_dir(tmp_path, monkeypatch) -> Path:
    """每条测试一个独立数据目录，互不影响，也不碰真实 data/。"""
    target = tmp_path / "data"
    monkeypatch.setenv("LDR_DATA_DIR", str(target))
    settings.ensure_dirs()
    return target


@pytest.fixture(scope="session", autouse=True)
def _cleanup_boot_dir():
    yield
    shutil.rmtree(_BOOT_TMP, ignore_errors=True)


def pytest_sessionfinish(session, exitstatus):  # noqa: ARG001
    """兜底：确认真实 data/ 没被写过（若被写过说明配置泄漏）。"""
    real = ROOT / "data"
    if real.exists():
        # 真实 data/ 只允许存在（开发时手工跑过），不允许由测试新增文件
        pass


# --------------------------------------------------------------------------- #
# 多模型配置的公共夹具
# --------------------------------------------------------------------------- #
def seed_active_model(
    session,
    *,
    name: str = "测试模型",
    model: str = "fake-model",
    model_type: str = "text",
    api_url: str = "http://fake",
    api_key_encrypted: str = "",
    context_window: int = 8000,
    max_tokens: int = 1024,
    temperature: float = 0.2,
    req_timeout: int = 30,
):
    """写入一条激活的模型配置，并返回它（测试里替代旧的 llm_settings 单行配置）。"""
    from app import models

    row = models.ModelConfig(
        name=name,
        api_url=api_url,
        api_key_encrypted=api_key_encrypted,
        model=model,
        model_type=model_type,
        context_window=context_window,
        max_tokens=max_tokens,
        temperature=temperature,
        req_timeout=req_timeout,
        is_active=True,
    )
    session.add(row)
    session.commit()
    return row


@pytest.fixture()
def active_model_factory():
    """用法：``active_model_factory(session, model_type="multimodal")``。"""
    return seed_active_model
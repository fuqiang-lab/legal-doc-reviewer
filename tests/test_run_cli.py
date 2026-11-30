"""部署前依赖与配置自检的回归测试：验证 run.py 的 deps / check 子命令行为。"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _run(*args: str, env_data: Path) -> subprocess.CompletedProcess[str]:
    import os

    env = dict(os.environ)
    env["LDR_DATA_DIR"] = str(env_data)
    env["PYTHONIOENCODING"] = "utf-8"
    return subprocess.run(
        [sys.executable, str(ROOT / "run.py"), *args],
        cwd=str(ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        timeout=180,
    )


def test_deps_reports_ready(tmp_path: Path):
    proc = _run("deps", env_data=tmp_path / "data")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "依赖齐备" in proc.stdout


def test_check_passes_without_libreoffice(tmp_path: Path):
    proc = _run("check", env_data=tmp_path / "data")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "自检通过" in proc.stdout
    # LibreOffice 缺失只能是警告，不能算失败（验收 A9 依赖该口径）
    if "缺少 LibreOffice" in proc.stdout:
        assert "WARN" in proc.stdout
    assert "失败 0 项" in proc.stdout


def test_check_creates_encryption_key_and_password(tmp_path: Path):
    data_dir = tmp_path / "data"
    proc = _run("check", env_data=data_dir)
    assert proc.returncode == 0
    assert (data_dir / ".encryption_key").exists()
    assert (data_dir / ".admin_password").exists()
    assert (data_dir / "redaction_rules.md").exists()
    password = (data_dir / ".admin_password").read_text(encoding="utf-8").strip()
    assert len(password) >= 16
    assert password not in {"admin", "123456"}


def test_check_reports_rule_errors_as_warning(tmp_path: Path):
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    (data_dir / "redaction_rules.md").write_text(
        "## 坏规则 | 类型 | 10\n```regex\n([unclosed\n```\n\n## 手机号 | 手机号 | 20\n```regex\n\\d{11}\n```\n",
        encoding="utf-8",
    )
    proc = _run("check", env_data=data_dir)
    assert proc.returncode == 0, "坏规则只是警告，不能阻断启动"
    assert "脱敏规则" in proc.stdout


def test_db_init_is_idempotent(tmp_path: Path):
    data_dir = tmp_path / "data"
    first = _run("db-init", env_data=data_dir)
    second = _run("db-init", env_data=data_dir)
    assert first.returncode == 0 and second.returncode == 0
    # 版本号随迁移增加而变化，这里断言"两次结果一致"，不写死具体版本
    assert "user_version=" in second.stdout
    assert first.stdout.split("user_version=")[1] == second.stdout.split("user_version=")[1]
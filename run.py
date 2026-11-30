"""法律文档分析系统命令行入口。

用法：
    python run.py check      环境自检（A1）
    python run.py deps       安装/修正依赖（部署时自动调用）
    python run.py db-init    建库 + 幂等迁移
    python run.py start      启动服务（后台，写 PID 文件）
    python run.py run        前台运行（容器/systemd 用）
    python run.py status     查看运行状态
    python run.py stop       停止后台服务
    python run.py test       跑全部单测
"""

from __future__ import annotations

import argparse
import compileall
import importlib
import json
import os
import platform
import socket
import subprocess
import time
import sys
import urllib.error
import urllib.request
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

# Windows 控制台默认 GBK，中文输出会乱码；统一改 UTF-8 并忽略个别不可编码字符
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[union-attr]
    except (AttributeError, ValueError):
        pass

from app import settings  # noqa: E402
from app.main import find_soffice, probe_dependencies  # noqa: E402

OK, WARN, FAIL = "OK  ", "WARN", "FAIL"

_REQ_FILE = BASE_DIR / "requirements.txt"


# --------------------------------------------------------------------------- #
# 部署期依赖准备
# --------------------------------------------------------------------------- #
def _parse_requirements() -> list[str]:
    """从 requirements.txt 读取依赖；文件缺失时退回 pyproject 的 dependencies。"""
    if _REQ_FILE.exists():
        items: list[str] = []
        for line in _REQ_FILE.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                items.append(line)
        return items
    return [
        "fastapi==0.139.0",
        "uvicorn[standard]==0.50.2",
        "SQLAlchemy==2.1.9",
        "Jinja2==3.1.6",
        "httpx==0.28.1",
        "PyMuPDF==1.28.2",
        "python-docx==1.2.0",
        "Pillow==12.3.0",
        "python-multipart==0.0.32",
        "cryptography==50.0.2",
    ]


def missing_requirements() -> list[str]:
    """返回尚未满足的依赖（逐项用 import 名探测，避免 importlib.metadata 名称差异）。"""
    missing: list[str] = []
    for module, label in settings.REQUIRED_MODULES:
        try:
            importlib.import_module(module)
        except Exception:  # noqa: BLE001
            missing.append(label)
    return missing


def cmd_deps(_args: argparse.Namespace) -> int:
    """确保依赖可用；缺失则 pip 安装。供 start / run 在部署首启时自动调用。"""
    settings.ensure_dirs()
    missing = missing_requirements()

    if not _REQ_FILE.exists():
        _REQ_FILE.write_text("\n".join(_parse_requirements()) + "\n", encoding="utf-8")
        print(f"已生成 {_REQ_FILE.name}")

    if not missing:
        print("[OK] 依赖齐备，跳过安装")
        return 0

    print(f"[WARN] 缺少依赖：{', '.join(missing)}，开始安装 ...")
    cmd = [sys.executable, "-m", "pip", "install", "-r", str(_REQ_FILE)]
    print("  $ " + " ".join(cmd))
    rc = subprocess.call(cmd, cwd=str(BASE_DIR))
    if rc != 0:
        print("[FAIL] 依赖安装失败，请检查网络或 pip 源（可设 PIP_INDEX_URL）")
        return 1

    missing = missing_requirements()
    if missing:
        print(f"[FAIL] 安装后仍缺：{', '.join(missing)}")
        return 1
    print("[OK] 依赖安装完成")
    return 0


# --------------------------------------------------------------------------- #
# 环境自检
# --------------------------------------------------------------------------- #
def _port_in_use(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.3)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def cmd_check(_args: argparse.Namespace) -> int:
    failures = 0
    warnings = 0
    print("=" * 62)
    print(f" {settings.APP_TITLE} {settings.VERSION} — 环境自检")
    print("=" * 62)

    # 1) Python 版本
    major, minor = sys.version_info[:2]
    if (major, minor) >= (3, 11):
        print(f"[{OK}] Python {platform.python_version()} ({sys.executable})")
    else:
        failures += 1
        print(f"[{FAIL}] Python {platform.python_version()} 需要 >= 3.11")

    # 2) 必需依赖
    for dep in probe_dependencies():
        if dep["ok"]:
            print(f"[{OK}] 依赖 {dep['module']}")
        else:
            failures += 1
            print(f"[{FAIL}] 依赖 {dep['module']}: {dep['error']}")

    # 3) 第三方库版本可读性
    try:
        import pymupdf

        print(f"[{OK}] PyMuPDF {pymupdf.__version__}")
    except Exception as exc:  # noqa: BLE001
        print(f"[{WARN}] PyMuPDF 版本读取失败: {exc}")
        warnings += 1

    try:
        import docx

        print(f"[{OK}] python-docx {getattr(docx, '__version__', 'unknown')}")
    except Exception as exc:  # noqa: BLE001
        print(f"[{WARN}] python-docx 版本读取失败: {exc}")
        warnings += 1

    # 4) LibreOffice（缺失属方案 2.5 的预期降级，不算失败）
    soffice = find_soffice()
    if soffice:
        print(f"[{OK}] LibreOffice {soffice}")
    else:
        warnings += 1
        print(f"[{WARN}] {settings.SOFFICE_MISSING_HINT}")
        print(f"       该状态不影响其他格式；.doc 附件将标记 failed，任务仍可 done（验收 A9）")

    # 5) 数据目录可写
    try:
        settings.ensure_dirs()
        probe_file = settings.data_dir() / ".write_probe"
        probe_file.write_text("ok", encoding="utf-8")
        probe_file.unlink()
        print(f"[{OK}] 数据目录可写 {settings.data_dir()}")
    except Exception as exc:  # noqa: BLE001
        failures += 1
        print(f"[{FAIL}] 数据目录不可写 {settings.data_dir()}: {exc}")

    # 6) 数据库 schema 版本
    try:
        ver = _read_user_version()
        print(f"[{OK}] SQLite schema user_version = {ver}")
    except Exception as exc:  # noqa: BLE001
        failures += 1
        print(f"[{FAIL}] 数据库不可用 {settings.db_path()}: {exc}")

    # 7) 加密密钥（API Key 用）
    try:
        from app import crypto

        key_file = crypto.ensure_key_file()
        if key_file.read_bytes().strip():
            print(f"[{OK}] 加密密钥就绪 {key_file}")
        else:
            failures += 1
            print(f"[{FAIL}] 加密密钥文件为空 {key_file}")
    except Exception as exc:  # noqa: BLE001
        failures += 1
        print(f"[{FAIL}] 加密密钥不可用：{exc}")

    # 8) 脱敏规则文档（人工可编辑的 Markdown）
    try:
        from app.services import redact_rules

        path = redact_rules.ensure_rules_file()
        parsed = redact_rules.parse_rules(path.read_text(encoding="utf-8"))
        if parsed.errors:
            warnings += 1
            print(f"[{WARN}] 脱敏规则有 {len(parsed.errors)} 处问题（生效 {len(parsed.rules)} 条）：{parsed.errors[0]}")
        else:
            print(f"[{OK}] 脱敏规则 {len(parsed.rules)} 条 ({path})")
    except Exception as exc:  # noqa: BLE001
        failures += 1
        print(f"[{FAIL}] 脱敏规则不可用：{exc}")

    # 9) 后台口令
    try:
        from app import auth

        pwd = auth.admin_password()
        print(f"[{OK}] 后台口令就绪（{len(pwd)} 位，文件 {auth.password_path()}）")
    except Exception as exc:  # noqa: BLE001
        failures += 1
        print(f"[{FAIL}] 后台口令不可用：{exc}")

    # 10) 端口
    if _port_in_use(settings.PORT):
        pid = _pid_on_port(settings.PORT)
        print(f"[{WARN}] 端口 {settings.PORT} 已被占用（PID={pid or '未知'}）")
        warnings += 1
    else:
        print(f"[{OK}] 端口 {settings.PORT} 可用")

    print("-" * 62)
    print(f"失败 {failures} 项，警告 {warnings} 项")
    if failures:
        print("结论：自检未通过")
        return 1
    print("结论：自检通过")
    return 0


def _read_user_version() -> int:
    import sqlite3

    path = settings.db_path()
    if not path.exists():
        return 0
    conn = sqlite3.connect(str(path), timeout=5)
    try:
        return int(conn.execute("PRAGMA user_version").fetchone()[0])
    finally:
        conn.close()


def _pid_on_port(port: int) -> str | None:
    """尽力查询占用端口的 PID；查不到返回 None（各平台命令不同，失败不报错）。"""
    try:
        if os.name == "nt":
            out = subprocess.run(
                ["netstat", "-ano", "-p", "TCP"], capture_output=True, text=True, timeout=10
            ).stdout
            for line in out.splitlines():
                parts = line.split()
                if len(parts) >= 5 and parts[1].endswith(f":{port}") and parts[3] == "LISTENING":
                    return parts[4]
        else:
            out = subprocess.run(
                ["ss", "-lptnH", f"sport = :{port}"], capture_output=True, text=True, timeout=10
            ).stdout
            for line in out.splitlines():
                if "pid=" in line:
                    return line.split("pid=")[1].split(",")[0]
    except Exception:  # noqa: BLE001
        return _read_pid_file()
    return _read_pid_file()


# --------------------------------------------------------------------------- #
# 数据库
# --------------------------------------------------------------------------- #
def cmd_db_init(_args: argparse.Namespace) -> int:
    settings.ensure_dirs()
    try:
        from app.database import init_db
    except ImportError:
        print(f"[{WARN}] app/database.py 尚未实现（步骤 4 引入），跳过建库")
        return 0
    init_db()
    print(f"[{OK}] 数据库就绪 {settings.db_path()} (user_version={_read_user_version()})")
    return 0


# --------------------------------------------------------------------------- #
# 生命周期
# --------------------------------------------------------------------------- #
def _pid_file() -> Path:
    return settings.data_dir() / "app.pid"


def _log_file() -> Path:
    return settings.data_dir() / "server.log"


def _read_pid_file() -> str | None:
    f = _pid_file()
    if not f.exists():
        return None
    try:
        return f.read_text(encoding="utf-8").strip() or None
    except OSError:
        return None


def _pid_alive(pid: int) -> bool:
    if os.name == "nt":
        out = subprocess.run(
            ["tasklist", "/FI", f"PID eq {pid}", "/NH"],
            capture_output=True,
            text=True,
            timeout=10,
        ).stdout
        return str(pid) in out
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _lan_ips() -> list[str]:
    ips: set[str] = set()
    try:
        hostname = socket.gethostname()
        for info in socket.getaddrinfo(hostname, None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.settimeout(0.3)
            s.connect(("8.8.8.8", 80))
            ips.add(s.getsockname()[0])
    except OSError:
        pass
    return sorted((ip for ip in ips if not ip.startswith("127.")), key=lambda x: x.count("."))


def _uvicorn_argv() -> list[str]:
    return [
        sys.executable,
        "-m",
        "uvicorn",
        "app.main:app",
        "--host",
        settings.HOST,
        "--port",
        str(settings.PORT),
    ]


def cmd_run(_args: argparse.Namespace) -> int:
    """前台运行：部署时先自动准备依赖，再启动服务。"""
    if cmd_deps(argparse.Namespace()) != 0:
        return 1
    cmd_db_init(argparse.Namespace())
    settings.ensure_dirs()
    print(f"监听 http://{settings.HOST}:{settings.PORT}")
    for ip in _lan_ips():
        print(f"  局域网访问 http://{ip}:{settings.PORT}")
    return subprocess.call(_uvicorn_argv(), cwd=str(BASE_DIR))


def _port_owner_pid() -> int | None:
    """返回正在监听该项目端口的进程 PID。"""
    found = _pid_on_port(settings.PORT)
    try:
        return int(found) if found else None
    except (TypeError, ValueError):
        return None


def _wait_for_port(pid: int, timeout: float = 30.0) -> int | None:
    """等待服务就绪，返回真正的监听进程 PID（uvicorn 会再 fork 一层）。"""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        owner = _port_owner_pid()
        if owner and _pid_alive(owner):
            return owner
        if not _pid_alive(pid):
            return None
        time.sleep(0.2)
    return None


def cmd_start(_args: argparse.Namespace) -> int:
    settings.ensure_dirs()
    pid = _read_pid_file()
    if pid and _pid_alive(int(pid)):
        print(f"[{WARN}] 已在运行 PID={pid}")
        return 0
    if _port_in_use(settings.PORT):
        print(f"[{FAIL}] 端口 {settings.PORT} 已被其他进程占用（PID={_pid_on_port(settings.PORT)}），拒绝启动")
        return 1
    if cmd_deps(argparse.Namespace()) != 0:
        return 1
    cmd_db_init(argparse.Namespace())

    log = open(_log_file(), "ab")
    try:
        proc = subprocess.Popen(
            _uvicorn_argv(),
            cwd=str(BASE_DIR),
            stdout=log,
            stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
    finally:
        log.close()

    listening = _wait_for_port(proc.pid)
    # 记录"真正监听端口"的进程，stop 才能彻底停掉（uvicorn 有多层进程）
    target = listening or proc.pid
    _pid_file().write_text(str(target), encoding="utf-8")
    (_pid_file().with_suffix(".parent")).write_text(str(proc.pid), encoding="utf-8")

    if listening is None:
        print(f"[{WARN}] 已启动但 30 秒内未就绪，请查看日志 {_log_file()}")
        return 1
    print(f"[{OK}] 已启动 PID={proc.pid}（监听进程 {listening}），日志 {_log_file()}")
    for ip in _lan_ips():
        print(f"  局域网访问 http://{ip}:{settings.PORT}")
    return 0


def cmd_stop(_args: argparse.Namespace) -> int:
    pid_txt = _read_pid_file()
    parent_file = _pid_file().with_suffix(".parent")
    parent_txt = parent_file.read_text(encoding="utf-8").strip() if parent_file.exists() else ""

    candidates = [p for p in {pid_txt, parent_txt, _pid_on_port(settings.PORT) and str(_pid_on_port(settings.PORT))} if p]
    if not candidates:
        print(f"[{WARN}] 未找到 PID 文件，视为未运行")
        return 0

    stopped: list[int] = []
    for pid_txt in candidates:
        try:
            pid = int(pid_txt)
        except ValueError:
            continue
        if not _pid_alive(pid):
            continue
        if os.name == "nt":
            subprocess.call(
                ["taskkill", "/PID", str(pid), "/T", "/F"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
            )
        else:
            try:
                os.kill(pid, 15)
            except OSError:
                pass
        stopped.append(pid)

    _pid_file().unlink(missing_ok=True)
    parent_file.unlink(missing_ok=True)

    deadline = time.monotonic() + 10
    while time.monotonic() < deadline and _port_in_use(settings.PORT):
        time.sleep(0.2)

    if _port_in_use(settings.PORT):
        print(f"[{FAIL}] 端口 {settings.PORT} 仍被占用（PID={_pid_on_port(settings.PORT)}）")
        return 1
    print(f"[{OK}] 已停止 {stopped or '（无存活进程）'}，端口 {settings.PORT} 已释放")
    return 0


def cmd_status(_args: argparse.Namespace) -> int:
    pid = _read_pid_file()
    if pid and _pid_alive(int(pid)):
        print(f"[{OK}] 运行中 PID={pid} 端口 {settings.PORT}")
    else:
        print(f"[{WARN}] 未运行（或 PID 文件过期）")
    url = f"http://127.0.0.1:{settings.PORT}/health"
    try:
        with urllib.request.urlopen(url, timeout=3) as resp:  # noqa: S310
            data = json.loads(resp.read().decode("utf-8"))
        print(f"[{OK}] /health -> {data.get('status')} v{data.get('version')} "
              f"LibreOffice={data.get('libreoffice')}")
        return 0
    except (urllib.error.URLError, OSError) as exc:
        print(f"[{WARN}] /health 不可达：{exc}")
        return 1


# --------------------------------------------------------------------------- #
# 测试
# --------------------------------------------------------------------------- #
def cmd_test(_args: argparse.Namespace) -> int:
    if not (BASE_DIR / "tests").exists():
        print(f"[{WARN}] tests/ 尚未创建")
        return 0
    return subprocess.call([sys.executable, "-m", "pytest", "tests", "-q"], cwd=str(BASE_DIR))


def cmd_build(_args: argparse.Namespace) -> int:
    """语法编译检查（部署前的快速兜底）。"""
    ok = compileall.compile_dir(str(BASE_DIR / "app"), quiet=1, force=True)
    print(f"[{OK}] 编译通过" if ok else f"[{FAIL}] 存在语法错误")
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="run.py", description=settings.APP_TITLE)
    sub = parser.add_subparsers(dest="cmd")
    commands = {
        "check": cmd_check,
        "deps": cmd_deps,
        "db-init": cmd_db_init,
        "start": cmd_start,
        "run": cmd_run,
        "status": cmd_status,
        "stop": cmd_stop,
        "test": cmd_test,
        "build": cmd_build,
    }
    for name, fn in commands.items():
        p = sub.add_parser(name)
        p.set_defaults(fn=fn)

    args = parser.parse_args(argv)
    if not getattr(args, "fn", None):
        parser.print_help()
        return 2
    return args.fn(args)


if __name__ == "__main__":
    raise SystemExit(main())
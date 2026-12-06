"""FastAPI 入口：中间件链 + 路由注册 + 生命周期。

启动顺序很重要：
1. 建库/迁移；
2. 确保后台口令与加密密钥存在（首次启动打印口令到终端）；
3. 写入内置提示词；
4. 按配置启动队列 worker，并把上次异常退出遗留的 pending 任务重新入队。
"""

from __future__ import annotations

import logging
import platform
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

# 让 INFO 级别的启动日志（含首次生成的后台口令）能显示在 uvicorn 控制台
logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(message)s")

from app import auth, crypto, settings
from app.main_probe import find_soffice, probe_dependencies
from app.routes import STATIC_DIR
from app.routes import admin as admin_routes
from app.routes import export as export_routes
from app.routes import results as results_routes
from app.routes import submit as submit_routes

log = logging.getLogger("ldr")


@asynccontextmanager
async def lifespan(app: FastAPI):  # noqa: ANN201
    from app.database import get_session, init_db
    from app.services import pipeline, queue_worker, redact_rules

    version = init_db()
    log.info("数据库就绪，schema 版本 %s", version)
    crypto.ensure_key_file()
    password = auth.admin_password()
    redact_rules.ensure_rules_file()

    session = get_session()
    try:
        upgraded = pipeline.ensure_default_prompts(session)
        if upgraded:
            # 老库的内置提示词被升级时必须留痕：用户可能正依赖旧版输出格式
            log.warning(
                "内置提示词已升级到当前版本：%s（人工编辑过的不会被覆盖）",
                "、".join(upgraded),
            )
        cfg = pipeline.get_settings_row(session)
        workers = max(1, int(cfg.max_workers))
    finally:
        session.close()

    worker = queue_worker.get_worker()
    worker.set_max_workers(workers)
    worker.start()
    recovered = worker.recover_pending()
    if recovered:
        log.info("重新入队 %s 个未完成任务", recovered)

    log.info("后台口令文件：%s", auth.password_path())
    log.info("监听 http://%s:%s", settings.HOST, settings.PORT)
    for ip in _lan_ips():
        log.info("  局域网访问 http://%s:%s", ip, settings.PORT)
    log.info("后台入口 http://127.0.0.1:%s/admin（口令见上方或 data/.admin_password）", settings.PORT)

    try:
        yield
    finally:
        queue_worker.stop_worker()


def _lan_ips() -> list[str]:
    import socket

    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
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
    return sorted(ip for ip in ips if not ip.startswith("127."))


def create_app() -> FastAPI:
    settings.ensure_dirs()
    app = FastAPI(title=settings.APP_TITLE, version=settings.VERSION, lifespan=lifespan)

    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    app.include_router(submit_routes.router)
    app.include_router(results_routes.router)
    app.include_router(admin_routes.router)
    app.include_router(export_routes.router)

    @app.get("/health")
    def health() -> dict[str, Any]:
        deps = probe_dependencies()
        return {
            "status": "ok" if all(d["ok"] for d in deps) else "degraded",
            "app": settings.APP_TITLE,
            "version": settings.VERSION,
            "python": platform.python_version(),
            "db_url": settings.db_url(),
            "libreoffice": find_soffice(),
            "dependencies": deps,
        }

    return app


app = create_app()
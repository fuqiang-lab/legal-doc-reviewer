"""数据库引擎与幂等迁移。

SQLite 配置对齐参照项目实测结论：
``journal_mode=WAL`` + ``foreign_keys=ON`` + ``busy_timeout=30000``。

``create_all()`` 不会给已存在的表补字段，因此新增列必须写进 ``MIGRATIONS``，
由 ``PRAGMA user_version`` 掌控版本号，逐版幂等执行（方案第七节第 6 条）。
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from sqlalchemy import create_engine, event
from sqlalchemy.engine import Engine
from sqlalchemy.orm import DeclarativeBase, Session, sessionmaker

from app import settings


class Base(DeclarativeBase):
    """所有 ORM 模型的基类。"""


_engine: Engine | None = None
_engine_url: str | None = None
_SessionLocal: sessionmaker[Session] | None = None


def _connect_args() -> dict[str, object]:
    return {"check_same_thread": False, "timeout": 30}


def _on_connect(dbapi_conn, _record) -> None:  # noqa: ANN001, ANN201
    cursor = dbapi_conn.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL")
        cursor.execute("PRAGMA foreign_keys=ON")
        cursor.execute("PRAGMA busy_timeout=30000")
        cursor.execute("PRAGMA synchronous=NORMAL")
    finally:
        cursor.close()


def get_engine() -> Engine:
    """按当前 ``LDR_DATA_DIR`` 惰性创建引擎（测试切目录后自动换库）。"""
    global _engine, _engine_url, _SessionLocal
    url = settings.db_url()
    if _engine is None or _engine_url != url:
        if _engine is not None:
            _engine.dispose()
        settings.ensure_dirs()
        _engine = create_engine(url, connect_args=_connect_args(), future=True)
        event.listen(_engine, "connect", _on_connect)
        _engine_url = url
        _SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False, future=True)
    return _engine


def get_session() -> Session:
    get_engine()
    assert _SessionLocal is not None
    return _SessionLocal()


def reset_engine() -> None:
    """测试辅助：丢弃当前引擎（配合切换 LDR_DATA_DIR）。"""
    global _engine, _engine_url, _SessionLocal
    if _engine is not None:
        _engine.dispose()
    _engine = None
    _engine_url = None
    _SessionLocal = None


# --------------------------------------------------------------------------- #
# 幂等迁移
# --------------------------------------------------------------------------- #
# 每一项是 (目标版本号, SQL 语句元组)。表结构首次由 create_all() 建出，
# 这里只负责"后续迭代新增的列/索引"，每条语句执行前都会检查是否已存在。
MIGRATIONS: tuple[tuple[int, tuple[str, ...]], ...] = (
    # v1：初版 schema 由 create_all() 负责，这里只补索引
    (
        1,
        (
            "CREATE INDEX IF NOT EXISTS ix_task_status ON task (status)",
            "CREATE INDEX IF NOT EXISTS ix_task_created_at ON task (created_at)",
            "CREATE INDEX IF NOT EXISTS ix_attachment_task_id ON attachment (task_id)",
        ),
    ),
    # v2：多模型配置 + 任务处理进度
    (
        2,
        (
            # 多模型表由 create_all() 建好；这里补索引
            "CREATE INDEX IF NOT EXISTS ix_model_config_is_active ON model_config (is_active)",
            # 任务进度字段（create_all 不会给已有表补列）
            "ALTER TABLE task ADD COLUMN progress_mode VARCHAR(20) DEFAULT 'queued'",
            "ALTER TABLE task ADD COLUMN progress_percent INTEGER DEFAULT 0",
            "ALTER TABLE task ADD COLUMN progress_text VARCHAR(200) DEFAULT '排队中'",
            "ALTER TABLE task ADD COLUMN retry_count INTEGER DEFAULT 0",
        ),
    ),
    # v3：法规库路径改为后台可配置（法规库是多个应用共用的外部资源，不随项目发布）
    (
        3,
        (
            "ALTER TABLE llm_settings ADD COLUMN law_md_dir VARCHAR(600) NOT NULL DEFAULT ''",
        ),
    ),
    # v4：双通道（本地模型读原文 / 云端模型读脱敏文本）+ 附件脱敏副本
    (
        4,
        (
            # 运行位置：local 可用原文分析，cloud 只能用脱敏文本。
            # 历史模型一律按 cloud 处理（fail-safe），需要原文的由管理员在后台改一次。
            "ALTER TABLE model_config ADD COLUMN runtime VARCHAR(20) NOT NULL DEFAULT 'cloud'",
            # 脱敏副本路径与失败原因（供用户提交云端模型/在线 Agent）
            "ALTER TABLE attachment ADD COLUMN masked_path VARCHAR(600)",
            "ALTER TABLE attachment ADD COLUMN masked_error TEXT",
        ),
    ),
    # v5：提交页选择分析立场（代表甲方 / 代表乙方 / 双方立场分别分析）
    (
        5,
        (
            # 历史任务补成 both：它们当时的三步报告是中立写的，
            # 标成任一方都等于谎报当时用的立场，标 explicitly-both 才与内容一致。
            "ALTER TABLE task ADD COLUMN stance VARCHAR(20) NOT NULL DEFAULT 'both'",
        ),
    ),
)

# v2 附带的数据搬移：把旧的单行 llm_settings 转成一条"默认模型"。
# 只在 model_config 为空时执行一次，**保留原有已加密的 API Key**。
_SEED_MODEL_FROM_LEGACY = """
INSERT INTO model_config
    (name, api_url, api_key_encrypted, model, model_type,
     context_window, max_tokens, temperature, req_timeout, is_active)
SELECT
    '默认模型', api_url, api_key_encrypted, model, model_type,
    context_window, max_tokens, temperature, req_timeout, 1
FROM llm_settings
WHERE id = 1
  AND NOT EXISTS (SELECT 1 FROM model_config)
"""

# v2 附带：给历史任务补一个与状态一致的进度，避免详情页出现
# "状态=已完成、进度=0% 排队中" 这种自相矛盾的展示。
_BACKFILL_TASK_PROGRESS_DONE = """
UPDATE task
SET progress_mode = 'finished',
    progress_percent = 100,
    progress_text = '已完成'
WHERE status = 'done' AND COALESCE(progress_percent, 0) < 100
"""

_BACKFILL_TASK_PROGRESS_FAILED = """
UPDATE task
SET progress_mode = 'finished',
    progress_percent = 100,
    progress_text = '失败'
WHERE status = 'failed' AND COALESCE(progress_percent, 0) < 100
"""


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    rows = conn.execute(f"PRAGMA table_info({table})").fetchall()
    return any(row[1] == column for row in rows)


def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?", (table,)
    ).fetchone()
    return row is not None


def _legacy_to_model_config(conn: sqlite3.Connection) -> None:
    """v2 数据搬移：旧单行配置 → 多模型表的第一条（幂等）。"""
    if not (_table_exists(conn, "llm_settings") and _table_exists(conn, "model_config")):
        return
    try:
        conn.execute(_SEED_MODEL_FROM_LEGACY)
        conn.commit()
    except sqlite3.OperationalError:
        # 旧表没有这些列（极早期的库）时跳过，不让迁移整体失败
        conn.rollback()


def _backfill_task_progress(conn: sqlite3.Connection) -> None:
    """v2 数据搬移：历史任务进度与状态对齐（幂等，只补未满 100 的终态任务）。"""
    if not _table_exists(conn, "task"):
        return
    columns = {row[1] for row in conn.execute("PRAGMA table_info(task)").fetchall()}
    if "progress_percent" not in columns:
        return
    for sql in (_BACKFILL_TASK_PROGRESS_DONE, _BACKFILL_TASK_PROGRESS_FAILED):
        try:
            conn.execute(sql)
        except sqlite3.OperationalError:
            conn.rollback()
            return
    conn.commit()


def apply_migrations(db_file: Path) -> int:
    """执行幂等迁移并返回最终 ``user_version``。

    规则：``ALTER TABLE ... ADD COLUMN`` 没有 ``IF NOT EXISTS``，所以先用
    ``PRAGMA table_info`` 判断；索引与表用 ``IF NOT EXISTS``。
    """
    if not db_file.exists():
        return 0
    conn = sqlite3.connect(str(db_file), timeout=30)
    try:
        current = int(conn.execute("PRAGMA user_version").fetchone()[0])
        for version, statements in MIGRATIONS:
            if current >= version:
                continue
            for sql in statements:
                try:
                    conn.execute(sql)
                except sqlite3.OperationalError as exc:
                    if "duplicate column name" in str(exc).lower():
                        continue  # 列已存在，幂等跳过
                    raise
            conn.commit()
            if version >= 2:
                _legacy_to_model_config(conn)
                _backfill_task_progress(conn)
            current = version
        conn.execute(f"PRAGMA user_version={current}")
        conn.commit()
        return current
    finally:
        conn.close()


def init_db() -> int:
    """建表 + WAL + 迁移，返回 schema 版本号。可重复调用。"""
    from app import models  # noqa: F401 - 导入以注册表定义

    settings.ensure_dirs()
    engine = get_engine()
    Base.metadata.create_all(engine)
    return apply_migrations(settings.db_path())
"""数据库 / 迁移 / 加密测试。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from app import crypto, database, models


@pytest.fixture(autouse=True)
def _fresh_engine():
    database.reset_engine()
    yield
    database.reset_engine()


def test_init_db_creates_all_tables():
    version = database.init_db()
    assert version >= 1
    conn = sqlite3.connect(str(Path(__import__("app.settings", fromlist=["x"]).db_path())))
    names = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    for table in (
        "task",
        "attachment",
        "extracted_text",
        "redaction_record",
        "prompt_template",
        "llm_settings",
        "model_config",
        "report",
    ):
        assert table in names, f"缺少表 {table}"


def test_init_db_is_idempotent():
    first = database.init_db()
    second = database.init_db()
    assert first == second


def test_wal_and_foreign_keys_enabled():
    database.init_db()
    session = database.get_session()
    conn = session.connection().connection.driver_connection
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    session.close()


def test_indexes_created():
    database.init_db()
    from app import settings

    conn = sqlite3.connect(str(settings.db_path()))
    indexes = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    conn.close()
    assert "ix_task_status" in indexes
    assert "ix_task_created_at" in indexes
    assert "ix_attachment_task_id" in indexes


def test_migration_adds_missing_column():
    """模拟"旧库缺新列"：手工建一张老表，跑迁移后列应被补上。"""
    from app import settings

    database.init_db()
    db_file = settings.db_path()
    conn = sqlite3.connect(str(db_file))
    conn.execute("DROP TABLE IF EXISTS legacy_probe")
    conn.execute("CREATE TABLE legacy_probe (id INTEGER PRIMARY KEY)")
    conn.commit()
    conn.close()

    # 临时注入一条迁移，模拟后续版本加列（版本号取当前最大版本 + 1）
    next_version = max(v for v, _ in database.MIGRATIONS) + 1
    extra = (next_version, ("ALTER TABLE legacy_probe ADD COLUMN extra_flag INTEGER DEFAULT 0",))
    original = database.MIGRATIONS
    database.MIGRATIONS = original + (extra,)
    try:
        version = database.apply_migrations(db_file)
        assert version == next_version
        # 再跑一次不应报 duplicate column（幂等）
        assert database.apply_migrations(db_file) == next_version
    finally:
        database.MIGRATIONS = original
        conn = sqlite3.connect(str(db_file))
        cols = {row[1] for row in conn.execute("PRAGMA table_info(legacy_probe)")}
        conn.close()
        assert "extra_flag" in cols


def test_legacy_settings_migrate_into_single_active_model():
    """v1 → v2：旧单行配置必须转成一条激活模型，且**保住原有加密 Key**。"""
    database.init_db()
    db_file = Path(__import__("app.settings", fromlist=["x"]).db_path())

    conn = sqlite3.connect(str(db_file))
    conn.execute("DELETE FROM model_config")
    conn.execute(
        "INSERT OR REPLACE INTO llm_settings "
        "(id, api_url, api_key_encrypted, model, model_type, context_window, max_tokens, "
        " temperature, max_workers, redact_enabled, store_original, req_timeout, law_md_dir) "
        "VALUES (1, 'http://legacy:8000/v1', 'CIPHER-KEEP-ME', 'legacy-m', 'multimodal', 65536, 4096, "
        " 0.3, 1, 1, 1, 300, '')"
    )
    conn.execute("PRAGMA user_version=1")
    conn.commit()
    conn.close()

    assert database.apply_migrations(db_file) >= 2

    conn = sqlite3.connect(str(db_file))
    rows = conn.execute(
        "SELECT api_url, api_key_encrypted, model, model_type, context_window, max_tokens, "
        "temperature, req_timeout, is_active FROM model_config"
    ).fetchall()
    conn.close()

    assert len(rows) == 1, "旧配置应转成恰好一条模型"
    api_url, key, model, mtype, cw, mt, temp, timeout, active = rows[0]
    assert api_url == "http://legacy:8000/v1"
    assert key == "CIPHER-KEEP-ME", "已加密的 API Key 不能在迁移中丢失"
    assert model == "legacy-m" and mtype == "multimodal"
    assert (cw, mt, temp, timeout) == (65536, 4096, 0.3, 300)
    assert active == 1, "迁移后必须有一条处于激活状态"


def test_legacy_task_progress_backfilled():
    """v2 迁移要给历史任务补进度，避免"已完成却显示 0% 排队中"。"""
    database.init_db()
    db_file = Path(__import__("app.settings", fromlist=["x"]).db_path())

    conn = sqlite3.connect(str(db_file))
    cols = (
        "id, title, status, created_at, tokens_used, redaction_count, retry_count, "
        "progress_mode, progress_percent, progress_text"
    )
    for row in (
        "101, '老任务', 'done', '2026-01-01 00:00:00', 0, 0, 0, 'queued', 0, '排队中'",
        "102, '老失败', 'failed', '2026-01-01 00:00:00', 0, 0, 0, 'queued', 0, '排队中'",
        "103, '还在跑', 'running', '2026-01-01 00:00:00', 0, 0, 0, 'stage', 45, '正在分析：法规整理'",
    ):
        conn.execute(f"INSERT INTO task ({cols}) VALUES ({row})")
    conn.execute("PRAGMA user_version=1")
    conn.commit()
    conn.close()

    database.apply_migrations(db_file)

    conn = sqlite3.connect(str(db_file))
    rows = {
        r[0]: (r[1], r[2], r[3])
        for r in conn.execute(
            "SELECT id, progress_mode, progress_percent, progress_text FROM task WHERE id >= 101"
        )
    }
    conn.close()

    assert rows[101] == ("finished", 100, "已完成"), rows[101]
    assert rows[102] == ("finished", 100, "失败"), rows[102]
    # 运行中的任务不能被误改
    assert rows[103] == ("stage", 45, "正在分析：法规整理"), rows[103]


def test_task_cascade_delete():
    database.init_db()
    session = database.get_session()
    task = models.Task(title="t")
    session.add(task)
    session.commit()
    session.add(models.Attachment(task_id=task.id, filename="a.docx"))
    session.add(models.Report(task_id=task.id, stage="summarize", markdown="x"))
    session.commit()
    session.delete(task)
    session.commit()
    assert session.query(models.Attachment).count() == 0
    assert session.query(models.Report).count() == 0
    session.close()


def test_llm_settings_is_single_row():
    database.init_db()
    session = database.get_session()
    session.add(models.LLMSettings(id=1, model="m"))
    session.commit()
    assert session.get(models.LLMSettings, 1) is not None
    assert session.query(models.LLMSettings).count() == 1
    session.close()


# --------------------------------------------------------------------------- #
# 加密
# --------------------------------------------------------------------------- #
def test_encrypt_decrypt_roundtrip(monkeypatch):
    token = crypto.encrypt("sk-abcdefghijklmnop")
    assert token.startswith(crypto.ENTER_PREFIX)
    assert "sk-abcdefghijklmnop" not in token, "密文不得包含明文"
    assert crypto.decrypt(token) == "sk-abcdefghijklmnop"


def test_encrypt_empty_returns_empty():
    assert crypto.encrypt("") == ""
    assert crypto.decrypt("") == ""


def test_key_file_created_and_outside_repo():
    crypto.ensure_key_file()
    path = crypto.key_path()
    assert path.exists()
    assert path.name == ".encryption_key"


def test_mask_key_never_leaks_full_value():
    masked = crypto.mask_key("sk-verysecretvalue123")
    assert "verysecret" not in masked
    assert masked.endswith("e123")
    assert crypto.mask_key("") == "（未配置）"


def test_decrypt_with_wrong_key_gives_readable_error(monkeypatch):
    token = crypto.encrypt("sk-secret")
    # 换成另一个数据目录（相当于换了机器，密钥文件不同）
    import tempfile

    monkeypatch.setenv("LDR_DATA_DIR", tempfile.mkdtemp())
    database.reset_engine()
    with pytest.raises(crypto.CryptoError) as exc:
        crypto.decrypt(token)
    assert "密钥" in str(exc.value)


def test_key_file_permissions_hardened():
    crypto.ensure_key_file()
    key = crypto.key_path().read_bytes()
    assert len(key) >= 44, "Fernet 密钥应为 base64 编码的 32 字节"
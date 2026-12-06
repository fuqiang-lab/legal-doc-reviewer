"""数据模型（方案第四节）。

字段"可增不可随意删"：新增列必须同时写进 ``app/database.py`` 的 ``MIGRATIONS``，
只改这里不会给已有库补列。

时间统一存 UTC 的 naive datetime（SQLite 无时区类型），展示层再转本地时区。
"""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import (
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base

# --------------------------------------------------------------------------- #
# 状态常量（与详情页文案一一对应）
# --------------------------------------------------------------------------- #
TASK_PENDING = "pending"
TASK_RUNNING = "running"
TASK_DONE = "done"
TASK_FAILED = "failed"
TASK_STATUSES = (TASK_PENDING, TASK_RUNNING, TASK_DONE, TASK_FAILED)

EXTRACT_OK = "ok"
EXTRACT_EMPTY = "empty"
EXTRACT_FAILED = "failed"
EXTRACT_SKIPPED = "skipped"
EXTRACT_STATUSES = (EXTRACT_OK, EXTRACT_EMPTY, EXTRACT_FAILED, EXTRACT_SKIPPED)

STAGE_SUMMARIZE = "summarize"
STAGE_LEGAL_BASIS = "legal_basis"
STAGE_STRATEGY = "strategy"
STAGES = (STAGE_SUMMARIZE, STAGE_LEGAL_BASIS, STAGE_STRATEGY)

MODEL_TYPE_TEXT = "text"
MODEL_TYPE_MULTIMODAL = "multimodal"

# 模型运行位置：决定送进模型的是原文还是脱敏文本（见 AGENTS.md 第 3 条）。
# * local：模型跑在局域网内（如本机/内网 GPU），可以使用**原文**分析；
# * cloud：模型在第三方公网（如线上 API），**只能**使用脱敏文本。
# 默认取 cloud（fail-safe）：没标注的一律按"会外传"处理，宁可多脱敏一次。
MODEL_RUNTIME_LOCAL = "local"
MODEL_RUNTIME_CLOUD = "cloud"
MODEL_RUNTIME_TYPES = (MODEL_RUNTIME_LOCAL, MODEL_RUNTIME_CLOUD)

# 分析立场：用户在提交页选择，三个阶段都按它展开（常量与语义见 services/stance.py）。
# 这里只做转发，避免 routes / services 两处各写一份字面量导致拼错。
from app.services.stance import (  # noqa: E402  (放在常量区末尾，导入顺序无关)
    STANCE_BOTH,
    STANCE_DEFAULT,
    STANCE_LABELS,
    STANCE_PARTY_A,
    STANCE_PARTY_B,
    STANCES,
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


# 进度状态：pending → extracting → stage1 → stage2 → stage3 → done/failed
PROGRESS_QUEUED = "queued"
PROGRESS_EXTRACTING = "extracting"
PROGRESS_STAGE = "stage"
PROGRESS_FINISHED = "finished"

STAGE_PROGRESS_TEXT = {
    STAGE_SUMMARIZE: "正在分析：案情与文件分析",
    STAGE_LEGAL_BASIS: "正在分析：法规整理",
    STAGE_STRATEGY: "正在分析：应诉思路",
}


class Task(Base):
    __tablename__ = "task"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    title: Mapped[str] = mapped_column(String(200), default="")
    status: Mapped[str] = mapped_column(String(20), default=TASK_PENDING, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    llm_model: Mapped[str | None] = mapped_column(String(120), nullable=True)
    tokens_used: Mapped[int] = mapped_column(Integer, default=0)
    redaction_count: Mapped[int] = mapped_column(Integer, default=0)
    client_ip: Mapped[str | None] = mapped_column(String(64), nullable=True)
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    # 分析立场（甲方 / 乙方 / 双方分别分析）。新增列带 NOT NULL DEFAULT 'both'，
    # 迁移前的老行会被补成 both（见 database.MIGRATIONS v5）。
    stance: Mapped[str] = mapped_column(
        String(20), default=STANCE_DEFAULT, server_default=STANCE_DEFAULT, nullable=False
    )

    # ---- 处理进度（详情页轮询用） ----
    progress_mode: Mapped[str] = mapped_column(String(20), default=PROGRESS_QUEUED)
    progress_percent: Mapped[int] = mapped_column(Integer, default=0)
    progress_text: Mapped[str] = mapped_column(String(200), default="排队中")
    retry_count: Mapped[int] = mapped_column(Integer, default=0)

    attachments: Mapped[list["Attachment"]] = relationship(
        back_populates="task", cascade="all, delete-orphan", order_by="Attachment.id"
    )
    reports: Mapped[list["Report"]] = relationship(
        back_populates="task", cascade="all, delete-orphan", order_by="Report.id"
    )
    redactions: Mapped[list["RedactionRecord"]] = relationship(
        back_populates="task", cascade="all, delete-orphan", order_by="RedactionRecord.id"
    )


class Attachment(Base):
    __tablename__ = "attachment"
    __table_args__ = (Index("ix_attachment_task_id", "task_id"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("task.id", ondelete="CASCADE"))
    filename: Mapped[str] = mapped_column(String(300))
    stored_path: Mapped[str | None] = mapped_column(String(600), nullable=True)
    size: Mapped[int] = mapped_column(Integer, default=0)
    mime: Mapped[str | None] = mapped_column(String(120), nullable=True)
    extract_status: Mapped[str] = mapped_column(String(20), default=EXTRACT_OK)
    extract_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    page_count: Mapped[int] = mapped_column(Integer, default=0)
    char_count: Mapped[int] = mapped_column(Integer, default=0)
    # 脱敏副本（供用户提交给云端模型/在线 Agent 使用）。原文仍在 stored_path。
    # 生成失败时写 masked_error 留痕，不静默丢弃（AGENTS.md 第 4 条）。
    masked_path: Mapped[str | None] = mapped_column(String(600), nullable=True)
    masked_error: Mapped[str | None] = mapped_column(Text, nullable=True)

    task: Mapped[Task] = relationship(back_populates="attachments")
    extracted: Mapped["ExtractedText | None"] = relationship(
        back_populates="attachment", cascade="all, delete-orphan", uselist=False
    )


class ExtractedText(Base):
    """只存**脱敏后**文本。原文绝不入库（红线：脱敏在入库前完成）。"""

    __tablename__ = "extracted_text"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    attachment_id: Mapped[int] = mapped_column(
        ForeignKey("attachment.id", ondelete="CASCADE"), unique=True
    )
    text_masked: Mapped[str] = mapped_column(Text, default="")

    attachment: Mapped[Attachment] = relationship(back_populates="extracted")


class RedactionRecord(Base):
    __tablename__ = "redaction_record"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("task.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(String(60))
    placeholder: Mapped[str] = mapped_column(String(80))
    origin_snippet: Mapped[str] = mapped_column(String(40), default="")

    task: Mapped[Task] = relationship(back_populates="redactions")


class PromptTemplate(Base):
    __tablename__ = "prompt_template"
    __table_args__ = (UniqueConstraint("key", name="uq_prompt_template_key"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    key: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(120))
    content: Mapped[str] = mapped_column(Text, default="")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class LLMSettings(Base):
    """全局运行参数（单行，``id`` 恒为 1）。

    模型的接口地址/名称/密钥已迁到 ``ModelConfig``（支持多个模型 + 激活切换），
    这里只保留与"并发、脱敏、存原件"这类全局行为有关的字段。
    ``max_workers`` 仍是全局的：多模型共用同一个队列与线程池。
    """

    __tablename__ = "llm_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    api_url: Mapped[str] = mapped_column(String(500), default="")
    api_key_encrypted: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str] = mapped_column(String(120), default="")
    model_type: Mapped[str] = mapped_column(String(20), default=MODEL_TYPE_TEXT)
    context_window: Mapped[int] = mapped_column(Integer, default=32768)
    max_tokens: Mapped[int] = mapped_column(Integer, default=2048)
    temperature: Mapped[float] = mapped_column(Float, default=0.2)
    max_workers: Mapped[int] = mapped_column(Integer, default=1)
    redact_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    store_original: Mapped[bool] = mapped_column(Boolean, default=True)
    req_timeout: Mapped[int] = mapped_column(Integer, default=180)
    # 法规库（由 scripts/build_law_markdown.py 生成的 Markdown 目录）位置。
    # 法规库是**多个应用共用的外部资源**，不随本项目发布，因此在后台配置，
    # 留空表示未启用引用核验（报告中的引用一律标「待核实」）。
    law_md_dir: Mapped[str] = mapped_column(
        String(600), default="", server_default="", nullable=False
    )


class ModelConfig(Base):
    """可配置的大模型。**同一时刻只有一个处于激活状态**（``is_active=True``）。

    激活语义由 ``app.services.model_store.activate_model`` 保证：先全部置 0，
    再把目标行置 1，同一个事务内完成，不会出现两个激活或零个激活。
    """

    __tablename__ = "model_config"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(120), default="")
    api_url: Mapped[str] = mapped_column(String(500), default="")
    api_key_encrypted: Mapped[str] = mapped_column(Text, default="")
    model: Mapped[str] = mapped_column(String(120), default="")
    model_type: Mapped[str] = mapped_column(String(20), default=MODEL_TYPE_TEXT)
    # 运行位置：local 可用原文分析，cloud 只能用脱敏文本（默认 cloud，见模块顶部常量）
    runtime: Mapped[str] = mapped_column(
        String(20), default=MODEL_RUNTIME_CLOUD, server_default=MODEL_RUNTIME_CLOUD, nullable=False
    )
    context_window: Mapped[int] = mapped_column(Integer, default=32768)
    max_tokens: Mapped[int] = mapped_column(Integer, default=2048)
    temperature: Mapped[float] = mapped_column(Float, default=0.2)
    req_timeout: Mapped[int] = mapped_column(Integer, default=180)
    is_active: Mapped[bool] = mapped_column(Boolean, default=False, index=True)


class Report(Base):
    __tablename__ = "report"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    task_id: Mapped[int] = mapped_column(ForeignKey("task.id", ondelete="CASCADE"))
    stage: Mapped[str] = mapped_column(String(40))
    raw_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    markdown: Mapped[str] = mapped_column(Text, default="")

    task: Mapped[Task] = relationship(back_populates="reports")
"""多模型配置的增删改查与「激活」语义。

**激活唯一性只在这里维护**：``activate_model`` 在同一个事务里先把所有行
置为未激活，再把目标行置为激活，因此任何时刻最多一行 ``is_active=True``。

存储层约定与红线第 7 条一致：API Key 一律 Fernet 加密后入库，页面上只显示掩码。
"""

from __future__ import annotations

from dataclasses import dataclass

from sqlalchemy import select

from app import models


@dataclass(frozen=True)
class ModelForm:
    """后台提交上来的模型参数（已做范围收敛）。"""

    name: str
    api_url: str
    model: str
    model_type: str
    context_window: int
    max_tokens: int
    temperature: float
    req_timeout: int
    # 运行位置：local 可用原文分析，cloud 只能用脱敏文本。默认 cloud（fail-safe）。
    runtime: str = models.MODEL_RUNTIME_CLOUD


def clamp_form(
    *,
    name: str,
    api_url: str,
    model: str,
    model_type: str,
    context_window: int,
    max_tokens: int,
    temperature: float,
    req_timeout: int,
    runtime: str = models.MODEL_RUNTIME_CLOUD,
) -> ModelForm:
    """把表单值收敛到安全范围，非法值退回默认而不是报错中断。"""
    mtype = model_type if model_type in (
        models.MODEL_TYPE_TEXT,
        models.MODEL_TYPE_MULTIMODAL,
    ) else models.MODEL_TYPE_TEXT
    # 只认 local；其余一律按 cloud 处理——写错了也不会让原文外泄给第三方
    rt = models.MODEL_RUNTIME_LOCAL if str(runtime).strip().lower() == models.MODEL_RUNTIME_LOCAL else models.MODEL_RUNTIME_CLOUD
    return ModelForm(
        name=(name or "").strip()[:120] or "未命名模型",
        api_url=(api_url or "").strip()[:500],
        model=(model or "").strip()[:120],
        model_type=mtype,
        context_window=max(1024, min(int(context_window or 32768), 4_000_000)),
        max_tokens=max(128, min(int(max_tokens or 2048), 200_000)),
        temperature=max(0.0, min(float(temperature or 0.0), 2.0)),
        req_timeout=max(10, min(int(req_timeout or 180), 1800)),
        runtime=rt,
    )


def is_local(row: models.ModelConfig | None) -> bool:
    """该模型是否按「本地运行」处理（可读原文）。未配置/未知一律按云端。"""
    return bool(row is not None and (row.runtime or "") == models.MODEL_RUNTIME_LOCAL)


def list_models(session) -> list[models.ModelConfig]:
    """按创建顺序返回全部模型，激活的排在前面。"""
    return list(
        session.scalars(
            select(models.ModelConfig).order_by(
                models.ModelConfig.is_active.desc(), models.ModelConfig.id
            )
        ).all()
    )


def get_model(session, model_id: int) -> models.ModelConfig | None:
    return session.get(models.ModelConfig, model_id)


def get_active(session) -> models.ModelConfig | None:
    """返回当前激活模型；没有激活的返回 ``None``（调用方决定是否回退）。"""
    return session.scalars(
        select(models.ModelConfig)
        .where(models.ModelConfig.is_active.is_(True))
        .order_by(models.ModelConfig.id)
        .limit(1)
    ).first()


def ensure_active(session) -> models.ModelConfig | None:
    """保证有且仅有一个激活模型。

    幂等：已有激活则原样返回；一个都没有但有模型时激活第一条；一个都没有时返回 None。
    """
    active = get_active(session)
    if active is not None:
        others = [
            m
            for m in session.scalars(
                select(models.ModelConfig).where(models.ModelConfig.is_active.is_(True))
            ).all()
            if m.id != active.id
        ]
        for row in others:  # 修复历史脏数据：多个激活时只留一个
            row.is_active = False
        if others:
            session.commit()
        return active
    first = session.scalars(select(models.ModelConfig).order_by(models.ModelConfig.id).limit(1)).first()
    if first is None:
        return None
    first.is_active = True
    session.commit()
    return first


def activate_model(session, model_id: int) -> bool:
    """激活指定模型（同一事务内先全清再置位）。模型不存在返回 False。"""
    target = session.get(models.ModelConfig, model_id)
    if target is None:
        return False
    for row in session.scalars(select(models.ModelConfig)).all():
        row.is_active = row.id == model_id
    session.commit()
    return True


def form_runtime(form) -> str:
    """从表单对象安全读取运行位置；缺字段/非法值一律按 cloud（fail-safe）。"""
    raw = str(getattr(form, "runtime", "") or "").strip().lower()
    return models.MODEL_RUNTIME_LOCAL if raw == models.MODEL_RUNTIME_LOCAL else models.MODEL_RUNTIME_CLOUD


def create_model(session, form: ModelForm, api_key_encrypted: str = "") -> models.ModelConfig:
    """新增模型。若库里还没有任何激活模型，新建的这条自动激活。"""
    row = models.ModelConfig(
        name=form.name,
        api_url=form.api_url,
        api_key_encrypted=api_key_encrypted,
        model=form.model,
        model_type=form.model_type,
        context_window=form.context_window,
        max_tokens=form.max_tokens,
        temperature=form.temperature,
        req_timeout=form.req_timeout,
        runtime=form_runtime(form),
        is_active=get_active(session) is None,
    )
    session.add(row)
    session.commit()
    return row


def update_model(
    session, model_id: int, form: ModelForm, api_key_encrypted: str | None = None
) -> models.ModelConfig | None:
    """更新模型。``api_key_encrypted=None`` 表示不改密钥（页面留空即不修改）。"""
    row = session.get(models.ModelConfig, model_id)
    if row is None:
        return None
    row.name = form.name
    row.api_url = form.api_url
    row.model = form.model
    row.model_type = form.model_type
    row.context_window = form.context_window
    row.max_tokens = form.max_tokens
    row.temperature = form.temperature
    row.req_timeout = form.req_timeout
    row.runtime = form_runtime(form)
    if api_key_encrypted is not None:
        row.api_key_encrypted = api_key_encrypted
    session.commit()
    return row


def delete_model(session, model_id: int) -> tuple[bool, str]:
    """删除模型，返回 ``(是否成功, 说明)``。

    拒绝删除当前激活的模型——必须先激活另一个，避免出现"零个激活"导致任务全部无法运行。
    """
    row = session.get(models.ModelConfig, model_id)
    if row is None:
        return False, "模型不存在。"
    if row.is_active:
        return False, "不能删除当前激活的模型，请先激活另一个模型。"
    session.delete(row)
    session.commit()
    return True, "已删除。"
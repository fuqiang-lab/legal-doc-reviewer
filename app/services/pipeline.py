"""三阶段分析流水线。

两条数据通道（见 DEVELOPMENT_PLAN 2.1）：

    原件 ──┬─► 抽取原文 ──► 本地模型分析（local）→ 三步报告（给用户看，含真实姓名）
           └─► 脱敏副本 ──► 云端模型分析（cloud）/ 用户提交在线 Agent

红线（AGENTS.md 第 2、3 条）：

1. **云端模型只收脱敏文本**：``runtime == cloud`` 时，拼进请求体的正文必须已经脱敏；
   ``runtime == local`` 时直接用原文——原文不出本机，故允许。
2. ``ExtractedText.text_masked`` 永远只存**脱敏后**文本，原文只存在于本次运行的
   ``raw_texts`` 字典里（用完即弃，不落库）。
3. 任何附件失败/为空/被跳过都在 ``Attachment`` 上留痕，并写进最终报告顶部。
4. 外部 IO 全部可注入：``call_llm_fn``、``sleep``、``convert_fn``、``soffice_path``、
   ``redact_fn``（脱敏副本用）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import select

from app import models
from app import settings
from app.models import (
    EXTRACT_EMPTY,
    EXTRACT_FAILED,
    EXTRACT_OK,
    EXTRACT_SKIPPED,
    STAGE_LEGAL_BASIS,
    STAGE_STRATEGY,
    STAGE_SUMMARIZE,
    STAGES,
)
from app.services import budget as budget_mod
from app.services import deidentify
from app.services import law_index
from app.services import redact as redact_mod
from app.services import redact_rules
from app.services import stance as stance_mod
from app.services.default_prompts import DEFAULT_PROMPTS, is_stale_default
from app.services.extract import (
    STATUS_OK,
    ExtractOutcome,
    extract_attachment,
    is_image,
)
from app.services.llm_client import (
    CallLLMFn,
    LLMCallResult,
    SleepFn,
    build_messages,
    default_sleep,
    make_http_caller,
    parse_json_loose,
)

ATTACH_SEPARATOR = budget_mod.ATTACH_SEPARATOR

# 脱敏副本放在任务目录下的子目录，和原件分开，避免被当作原件导出
MASKED_SUBDIR = "masked"


@dataclass
class StageOutput:
    stage: str
    title: str
    ok: bool
    content: str = ""
    parsed: Any | None = None
    markdown: str = ""
    raw_json: str | None = None
    tokens: int = 0
    error: str = ""


@dataclass
class PipelineResult:
    ok: bool
    error: str = ""
    redaction_count: int = 0
    tokens_used: int = 0
    stages: list[StageOutput] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


# --------------------------------------------------------------------------- #
# 提示词 / 设置读取
# --------------------------------------------------------------------------- #
def ensure_default_prompts(session) -> list[str]:
    """写入内置提示词，并把**未被人工修改过**的旧版内置升级到当前版本。

    - 缺这个 key → 插入当前内置；
    - 正文仍是某个历史内置版本（见 ``default_prompts.LEGACY_CONTENT_HASHES``）→ 覆盖为当前内置；
    - 正文被人工改过 → 原样保留，绝不覆盖。

    只做「缺就插入」会让老部署永远停在旧默认值上（旧 summarize 缺 stance_note、
    还要求姓名原样保留），所以这里必须做内容比对。返回被升级的 key，便于启动日志留痕。
    """
    existing = {p.key: p for p in session.scalars(select(models.PromptTemplate)).all()}
    upgraded: list[str] = []
    for item in DEFAULT_PROMPTS:
        row = existing.get(item.key)
        if row is None:
            session.add(
                models.PromptTemplate(key=item.key, title=item.title, content=item.content, enabled=True)
            )
            continue
        if is_stale_default(item.key, row.content):
            row.content = item.content
            row.title = item.title
            upgraded.append(item.key)
    session.commit()
    return upgraded


def get_settings_row(session) -> models.LLMSettings:
    row = session.get(models.LLMSettings, 1)
    if row is None:
        row = models.LLMSettings(id=1)
        session.add(row)
        session.commit()
    return row


def get_active_model(session) -> models.ModelConfig | None:
    """取当前激活的模型；没有任何模型时返回 None（调用方写可读错误）。"""
    from app.services import model_store

    return model_store.ensure_active(session)


def set_progress(session, task: models.Task, mode: str, percent: int, text: str) -> None:
    """更新任务进度并立即提交，供详情页轮询读取。

    之所以每次 ``commit``：进度必须对其他线程（HTTP 请求）立即可见，
    所以不能攒到任务结束再写。
    """
    task.progress_mode = mode
    task.progress_percent = max(0, min(int(percent), 100))
    task.progress_text = text[:200]
    session.commit()


def load_prompts(session) -> dict[str, models.PromptTemplate]:
    rows = session.scalars(select(models.PromptTemplate)).all()
    found = {row.key: row for row in rows}
    missing = [p for p in DEFAULT_PROMPTS if p.key not in found]
    for item in missing:
        # 兜底：后台被误删时仍能跑，但会记 note
        found[item.key] = models.PromptTemplate(
            key=item.key, title=item.title, content=item.content, enabled=True
        )
    return found


# --------------------------------------------------------------------------- #
# 报告渲染
# --------------------------------------------------------------------------- #
def _render_summary(parsed: dict[str, Any] | None, fallback: str) -> str:
    if not isinstance(parsed, dict):
        return fallback.strip() or "（本阶段未返回可用内容）"
    out: list[str] = []
    if parsed.get("summary"):
        out.append(str(parsed["summary"]).strip())
    # 立场对应：材料没写「甲方/乙方」时，模型对甲乙方与原告/被告的对应关系要写出来，
    # 否则「代表甲方」的结论在用户眼里无从校验。
    if parsed.get("stance_note"):
        out.append(f"\n**立场对应**　{str(parsed['stance_note']).strip()}")
    parties = parsed.get("parties") or []
    if parties:
        out.append("\n**当事人**")
        for p in parties:
            if isinstance(p, dict):
                out.append(f"- {p.get('role', '')}：{p.get('name', '')}")
    if parsed.get("disputes"):
        out.append("\n**争议焦点**")
        out.extend(f"- {d}" for d in parsed["disputes"])
    if parsed.get("timeline"):
        out.append("\n**时间线**")
        for item in parsed["timeline"]:
            if isinstance(item, dict):
                out.append(f"- {item.get('date', '')}　{item.get('event', '')}")
            else:
                out.append(f"- {item}")
    if parsed.get("key_facts"):
        out.append("\n**关键事实**")
        out.extend(f"- {k}" for k in parsed["key_facts"])
    if parsed.get("amounts"):
        out.append("\n**涉及金额**")
        out.extend(f"- {a}" for a in parsed["amounts"])
    if parsed.get("missing_info"):
        out.append("\n**材料缺失**")
        out.extend(f"- {m}" for m in parsed["missing_info"])
    return "\n".join(out) if out else fallback.strip()


def _render_legal(parsed: dict[str, Any] | None, fallback: str) -> str:
    if not isinstance(parsed, dict):
        return fallback.strip() or "（本阶段未返回可用内容）"
    rows: list[str] = ["| 法律 | 条文 | 要点 | 来源 | 状态 |", "|---|---|---|---|---|"]
    laws = parsed.get("laws") or []
    for item in laws:
        if not isinstance(item, dict):
            continue
        status = "确认" if str(item.get("confidence", "")).lower() == "confirmed" else "**待核实**"
        rows.append(
            "| {law} | {art} | {content} | {src} | {status} |".format(
                law=item.get("law_name", ""),
                art=item.get("article", ""),
                content=str(item.get("content", "")).replace("\n", " ").replace("|", "\\|"),
                src=str(item.get("source", "")).replace("|", "\\|"),
                status=status,
            )
        )
    out = "\n".join(rows) if len(rows) > 2 else "（未整理出可确认的法条条目）"
    if parsed.get("verify_note"):
        out += f"\n\n> 核实说明：{parsed['verify_note']}"
    return out


# 核验状态 -> 报告中显示的文字
_VERIFY_LABELS = {
    "confirmed": "✓ 已核验",
    "mismatch": "**⚠️ 与库中原文不符**",
    "no_article": "**待核实**（库中无此条）",
    "no_law": "**待核实**（库中无此法）",
    "no_library": "待核实（法规库未建立）",
}

# 模型自己标注「待核实」时的标记。库核验通过也不能抹掉它：
# 库里有此条 ≠ 该条适用于本案，适用性判断仍应由人工复核。
_MODEL_UNSURE = "🔍 已核验，但模型对适用性存疑"


def verify_legal_items(
    parsed: dict[str, Any] | None,
    index: dict[str, law_index.LawDoc],
) -> tuple[list[dict[str, Any]], list[str]]:
    """用法规库核验 legal_basis 的每条引用。

    返回 (核验后的条目列表, 给报告备注用的说明)。条目里会带上 ``verify_status``、
    ``library_text`` 与 ``source_file``，未通过的引用**保留**但强制标注，
    绝不静默丢弃（红线 4）。
    """
    if not isinstance(parsed, dict):
        return [], []

    laws = parsed.get("laws") or []
    items: list[dict[str, Any]] = []
    notes: list[str] = []
    counts: dict[str, int] = {}

    for raw in laws:
        if not isinstance(raw, dict):
            continue
        item = dict(raw)
        law_name = str(item.get("law_name", "")).strip()
        article = str(item.get("article", "")).strip()

        if not index:
            result = law_index.verify_citation(index, law_name, article)
        elif not law_name or not article:
            # 连法名/条号都没给，按待核实处理
            result = law_index.VerifyResult(
                status=law_index.STATUS_LAW_MISSING,
                law_name=law_name,
                article=article,
                message="未给出法律名称或条文号，无法核验",
            )
        else:
            result = law_index.verify_citation(index, law_name, article, str(item.get("content", "")))

        item["verify_status"] = result.status
        item["verify_message"] = result.message
        item["library_text"] = result.library_text
        if result.law_doc is not None:
            item["law_name"] = result.law_doc.title
            item["source_file"] = result.law_doc.source_file
            # 内容不符时以库中原文为准，避免把记错的内容写进报告
            if result.status == law_index.STATUS_CONTENT_MISMATCH:
                item["model_content"] = item.get("content", "")
                item["content"] = result.library_text
        counts[result.status] = counts.get(result.status, 0) + 1
        items.append(item)

    total = len(items)
    if total:
        ok_n = counts.get(law_index.STATUS_CONFIRMED, 0)
        bad = total - ok_n
        if counts.get(law_index.STATUS_LIBRARY_ABSENT):
            notes.append(
                f"[legal_basis] 法规库未建立，{total} 条引用均未核验；"
                "请先运行 scripts/build_law_markdown.py 生成法规库"
            )
        elif bad:
            detail = "、".join(
                f"{_VERIFY_LABELS.get(k, k)} {v} 条"
                for k, v in counts.items()
                if k != law_index.STATUS_CONFIRMED
            )
            notes.append(f"[legal_basis] 共 {total} 条引用，法规库核验通过 {ok_n} 条，未通过：{detail}")
        else:
            notes.append(f"[legal_basis] 共 {total} 条引用，全部通过法规库核验")
    return items, notes


def _render_legal_verified(
    parsed: dict[str, Any] | None,
    fallback: str,
    items: list[dict[str, Any]],
    *,
    with_party_view: bool = False,
) -> str:
    """渲染带核验状态的法规整理结果。

    ``with_party_view`` 只在立场为「双方分别分析」时为 True：此时额外渲染
    ``by_party`` 对照块，把每条引用落到「对甲方有利 / 对乙方有利 / 双方均相关」，
    让用户看得见双方立场下各自能用哪些依据。单方立场的报告不出现这段。
    """
    if not isinstance(parsed, dict):
        return fallback.strip() or "（本阶段未返回可用内容）"

    if not items:
        return _render_legal(parsed, fallback)

    rows = ["| 法律 | 条文 | 要点 | 来源 | 核验 |", "|---|---|---|---|---|"]
    for item in items:
        status = item.get("verify_status", "")
        label = _VERIFY_LABELS.get(status, status)
        # 模型自己标了 to_verify 而库核验通过时，两件事都要表达出来：
        # 条号与原文对得上，但该条是否适用于本案仍待人工判断。
        model_confidence = str(item.get("confidence", "")).lower()
        if status == law_index.STATUS_CONFIRMED and model_confidence != "confirmed":
            label = _MODEL_UNSURE
        content = str(item.get("content", "")).replace("\n", " ").replace("|", "\\|")
        source = (
            item.get("source_file")
            or str(item.get("source", "")).replace("|", "\\|")
        )
        rows.append(
            "| {law} | {art} | {content} | {src} | {status} |".format(
                law=str(item.get("law_name", "")).replace("|", "\\|"),
                art=str(item.get("article", "")).replace("|", "\\|"),
                content=content,
                src=str(source).replace("|", "\\|"),
                status=label,
            )
        )

    out = "\n".join(rows)

    if with_party_view:
        out += _render_legal_by_party(parsed)

    # 与库中原文不符的条目，把差异单列出来，方便人工对照
    mismatched = [i for i in items if i.get("verify_status") == law_index.STATUS_CONTENT_MISMATCH]
    if mismatched:
        out += "\n\n**以下条目模型所述内容与法规库原文不一致，已改用库中原文：**"
        for item in mismatched:
            out += (
                f"\n\n- 《{item.get('law_name', '')}》{item.get('article', '')}"
                f"\n  - 库中原文：{str(item.get('library_text', '')).replace(chr(10), ' ')}"
                f"\n  - 模型原文：{str(item.get('model_content', '')).replace(chr(10), ' ')}"
            )

    if parsed.get("verify_note"):
        out += f"\n\n> 模型核实说明：{parsed['verify_note']}"
    return out


def _render_legal_by_party(parsed: dict[str, Any]) -> str:
    """双方立场下的法规对照块。

    模型没给 ``by_party`` 时**明说**没给（降级留痕），而不是假装已经按立场分类——
    用户选了双方立场，却没看到双方内容时，必须知道这是模型没照做。
    """
    buckets = stance_mod.legal_by_party_block(parsed)
    if not buckets:
        return (
            "\n\n> ⚠️ 本次选择的是「双方立场分别分析」，但模型未返回 by_party 分类，"
            "以下依据未按甲乙方拆分，请人工区分。"
        )
    lines = ["", "**双方立场下的依据分布**"]
    for bucket in (*stance_mod.FAVOR_OPTIONS, stance_mod.FAVOR_UNKNOWN):
        entries = buckets.get(bucket)
        if not entries:
            continue
        lines.append(f"\n*{bucket}*")
        lines.extend(f"- {entry}" for entry in entries)
    return "\n".join(lines)


def _render_strategy(parsed: dict[str, Any] | None, fallback: str) -> str:
    if not isinstance(parsed, dict):
        return fallback.strip() or "（本阶段未返回可用内容）"
    out: list[str] = []
    if parsed.get("positions"):
        out.append("**主张与立场**")
        out.extend(f"- {x}" for x in parsed["positions"])
    if parsed.get("defense_arguments"):
        out.append("\n**抗辩要点**")
        for item in parsed["defense_arguments"]:
            if isinstance(item, dict):
                out.append(f"- {item.get('point', '')}　（依据：{item.get('basis', '未注明')}）")
            else:
                out.append(f"- {item}")
    if parsed.get("evidence_directions"):
        out.append("\n**举证方向**")
        for item in parsed["evidence_directions"]:
            if isinstance(item, dict):
                out.append(f"- {item.get('item', '')}　→ {item.get('purpose', '')}")
            else:
                out.append(f"- {item}")
    if parsed.get("risks"):
        out.append("\n**风险提示**")
        for item in parsed["risks"]:
            if isinstance(item, dict):
                out.append(
                    f"- [{item.get('level', '?')}] {item.get('risk', '')}　应对：{item.get('mitigation', '')}"
                )
            else:
                out.append(f"- {item}")
    if parsed.get("next_steps"):
        out.append("\n**下一步**")
        out.extend(f"- {x}" for x in parsed["next_steps"])
    return "\n".join(out) if out else fallback.strip()


def _render_strategy_for_stance(
    parsed: dict[str, Any] | None, fallback: str, stance: str
) -> str:
    """按立场渲染第三阶段。

    * 单方立场：与通用渲染完全一致（报告里**不出现**对方立场的思路）；
    * 双方立场：优先渲染 ``by_party``（甲乙各一套）；模型没给时回落到通用渲染，
      并在开头写明「模型未按双方立场拆分」，不静默把单套思路当成两套。
    """
    if not stance_mod.is_both(stance):
        return _render_strategy(parsed, fallback)
    if not isinstance(parsed, dict):
        return fallback.strip() or "（本阶段未返回可用内容）"
    by_party = stance_mod.render_strategy_parties(parsed)
    if by_party:
        return by_party
    if not any(parsed.get(k) for k in ("positions", "defense_arguments", "evidence_directions", "risks")):
        return fallback.strip() or "（本阶段未返回可用内容）"
    return (
        "> ⚠️ 本次选择的是「双方立场分别分析」，但模型未返回 by_party 的双方内容，"
        "以下为未区分立场的通用思路，请人工拆分到甲乙方。\n\n"
        + _render_strategy(parsed, fallback)
    )


RENDERERS = {
    STAGE_SUMMARIZE: _render_summary,
    STAGE_LEGAL_BASIS: _render_legal,
    STAGE_STRATEGY: _render_strategy,
}


# --------------------------------------------------------------------------- #
# 材料与告警区
# --------------------------------------------------------------------------- #
def build_warnings_block(attachments: list[models.Attachment]) -> list[str]:
    """把"未参与分析/解析失败"的附件显式列在报告最前面（红线 3）。

    注意：多模态模型下图片的 ``extract_status`` 也是 ``skipped``（没有文字层），
    但图片**确实参与了分析**，因此只在 ``extract_error`` 未标注"已送入模型"时才告警。
    """
    lines: list[str] = []
    failed = [a for a in attachments if a.extract_status == EXTRACT_FAILED]
    empty = [a for a in attachments if a.extract_status == EXTRACT_EMPTY]
    skipped = [
        a
        for a in attachments
        if a.extract_status == EXTRACT_SKIPPED and "已随第一阶段请求直接送入模型" not in (a.extract_error or "")
    ]
    if failed:
        lines.append(f"> ⚠️ **{len(failed)} 个附件解析失败，未参与分析：**")
        lines.extend(f"> - {a.filename}：{a.extract_error or '未知原因'}" for a in failed)
    if empty:
        lines.append(f"> ⚠️ **{len(empty)} 个附件未解析出文字，未参与分析：**")
        lines.extend(f"> - {a.filename}：{a.extract_error or '内容为空'}" for a in empty)
    if skipped:
        lines.append(f"> ⚠️ **因模型不支持，{len(skipped)} 个图片附件未参与分析：**")
        lines.extend(f"> - {a.filename}：{a.extract_error or '需多模态模型'}" for a in skipped)
    if lines:
        lines.append("> 以上内容仅依据参与分析的附件得出，结论可能不完整。")
    return lines


def build_material_text(attachments: list[models.Attachment], texts: dict[int, str]) -> str:
    """拼接参与分析的材料。附件按 ``=== 附件 N：文件名`` 分块，便于 budget 整块丢弃。"""
    parts: list[str] = []
    index = 0
    for att in attachments:
        if att.extract_status != EXTRACT_OK:
            continue
        body = texts.get(att.id, "")
        if not body.strip():
            continue
        index += 1
        parts.append(f"{ATTACH_SEPARATOR}{index}：{att.filename} ===\n{body}")
    return "".join(parts)


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
def run_pipeline(
    task_id: int,
    session_factory,
    *,
    call_llm_fn: CallLLMFn | None = None,
    sleep: SleepFn = default_sleep,
    convert_fn=None,
    soffice_path: str | None = None,
    call_llm_factory=None,
    redact_fn=None,
) -> PipelineResult:
    """执行一次完整分析。返回结构化结果，**不抛异常**（失败写进 Task.error）。

    送进模型的是原文还是脱敏文本，由**模型配置的 runtime** 决定（不在这里判断）：
    ``local`` → 原文；``cloud`` → 脱敏文本。
    """
    session = session_factory()
    result = PipelineResult(ok=False)
    try:
        task = session.get(models.Task, task_id)
        if task is None:
            return PipelineResult(ok=False, error=f"任务 {task_id} 不存在")

        cfg = get_settings_row(session)
        model_cfg = get_active_model(session)
        if model_cfg is None:
            task.status = models.TASK_FAILED
            task.error = "尚未配置任何大模型，请到后台「模型配置」新增并激活一个模型。"
            task.progress_mode = models.PROGRESS_FINISHED
            task.progress_percent = 100
            task.progress_text = "失败：未配置模型"
            session.commit()
            return PipelineResult(ok=False, error=task.error)

        prompts = load_prompts(session)
        # 立场在提交时确定，三个阶段都按它展开；历史任务/脏数据统一收敛到默认值。
        task_stance = stance_mod.normalize_stance(getattr(task, "stance", None))
        if task_stance != getattr(task, "stance", None):
            task.stance = task_stance
            session.commit()
        both_stance = stance_mod.is_both(task_stance)
        attachments = (
            session.scalars(
                select(models.Attachment)
                .where(models.Attachment.task_id == task_id)
                .order_by(models.Attachment.id)
            )
            .all()
        )

        # 允许外部按设置构造真实调用器（生产路径），测试则直接注入假实现
        if call_llm_fn is None and call_llm_factory is not None:
            call_llm_fn = call_llm_factory(model_cfg)
        if call_llm_fn is None:
            from app.crypto import decrypt

            call_llm_fn = make_http_caller(model_cfg.api_url, decrypt(model_cfg.api_key_encrypted))

        set_progress(session, task, models.PROGRESS_EXTRACTING, 5, "正在抽取文本并生成脱敏副本")

        # 送进模型的是原文还是脱敏文本，只看模型标在哪边跑（见 AGENTS.md 第 3 条）：
        # 本地模型不出本机 → 允许原文；云端模型 → 必须脱敏。
        from app.services import model_store

        use_raw = model_store.is_local(model_cfg)

        # ---- 1) 抽取 + 脱敏 ----
        if cfg.redact_enabled:
            rules_doc = redact_rules.load_rules()
        else:
            rules_doc = None
        if rules_doc is not None and rules_doc.errors:
            result.notes.append("脱敏规则文档存在问题：" + "；".join(rules_doc.errors[:3]))

        total_redactions = 0
        masked_texts: dict[int, str] = {}
        # 原文只存在于本次运行的内存里，**不落库**（红线 2）
        raw_texts: dict[int, str] = {}
        image_paths: list[Path] = []
        for att in attachments:
            stored = Path(att.stored_path) if att.stored_path else None
            outcome: ExtractOutcome
            if stored is None or not stored.exists():
                outcome = ExtractOutcome(
                    EXTRACT_FAILED, mime=att.mime or "", error="原始文件未保存（store_original 关闭或已丢失）"
                )
            else:
                outcome = extract_attachment(
                    stored,
                    att.filename,
                    convert_fn=convert_fn,
                    soffice_path=soffice_path,
                )

            att.extract_status = outcome.status
            att.extract_error = outcome.error or None
            att.page_count = outcome.page_count
            att.mime = outcome.mime or att.mime

            if outcome.status == EXTRACT_OK:
                if cfg.redact_enabled and rules_doc is not None:
                    red = redact_mod.redact_text(outcome.text, rules_doc.rules)
                    masked = red.text
                    for item in red.items:
                        session.add(
                            models.RedactionRecord(
                                task_id=task_id,
                                kind=item.kind,
                                placeholder=item.placeholder,
                                origin_snippet=item.origin_snippet,
                            )
                        )
                    total_redactions += red.count
                else:
                    masked = outcome.text
                    result.notes.append("本次任务关闭了脱敏（redact_enabled=False），敏感信息可能进入模型请求")
                att.char_count = len(masked)
                # 脱敏文本永远入库（ExtractedText 只存脱敏文本，红线 2）
                masked_texts[att.id] = masked
                # 原文只在本地模型通道使用，保存在内存字典里
                if use_raw:
                    raw_texts[att.id] = outcome.text
                existing = session.scalar(
                    select(models.ExtractedText).where(models.ExtractedText.attachment_id == att.id)
                )
                if existing is None:
                    session.add(models.ExtractedText(attachment_id=att.id, text_masked=masked))
                else:
                    existing.text_masked = masked
            else:
                att.char_count = 0
                if outcome.status == EXTRACT_SKIPPED and stored is not None and stored.exists():
                    if model_cfg.model_type == models.MODEL_TYPE_MULTIMODAL and is_image(stored):
                        image_paths.append(stored)
                        # 多模态下 skipped 只表示"没有文字层"，不是"没有参与分析"
                        att.extract_error = f"{outcome.error}（已随第一阶段请求直接送入模型看图）"
                        result.notes.append(f"图片 {att.filename} 以多模态方式直接交给模型")
                    else:
                        att.extract_error = (
                            f"{outcome.error}；当前模型类型为 {model_cfg.model_type or 'text'}，"
                            "无法读图，该附件未参与分析，请改用多模态模型"
                        )
                        result.notes.append(
                            f"图片 {att.filename} 未参与分析：模型类型为 {model_cfg.model_type or 'text'}"
                        )
            session.commit()

        # 通道说明写进备注，用户一眼能看出这份报告用的是原文还是脱敏文本
        if use_raw:
            result.notes.append(
                "本次分析使用的是【原文】（模型标记为本地运行），报告中会包含真实姓名与证件号等敏感信息"
            )
        else:
            result.notes.append(
                "本次分析使用的是【脱敏文本】（模型标记为云端运行），人名/公司名为拼音首字母化名"
            )
        # 立场同样留痕：报告内容的方向性来自这里，事后必须看得出当时选的是哪种。
        result.notes.append(f"本次分析立场：{stance_mod.stance_label(task_stance)}")

        # ---- 1.1) 附件脱敏副本（供提交云端模型/在线 Agent） ----
        # 脱敏开关关闭时不生成"脱敏副本"：否则会产出一份名字叫 masked、实际是原文的文件，
        # 用户拿去提交云端反而更容易外泄。此时明确留痕，不静默。
        masked_dir = Path(settings.attachments_dir()) / str(task_id) / MASKED_SUBDIR
        for att in attachments:
            if not cfg.redact_enabled:
                att.masked_path = None
                att.masked_error = "后台已关闭脱敏开关，未生成脱敏副本（不得用于提交云端模型）"
                continue
            if att.extract_status not in (EXTRACT_OK, EXTRACT_SKIPPED):
                # 原件都解析不出来，没有生成脱敏件的基础；原因已在 extract_error 留痕
                att.masked_path = None
                att.masked_error = att.extract_error or "原件不可用，未生成脱敏副本"
                continue
            stored = Path(att.stored_path) if att.stored_path else None
            if stored is None or not stored.exists():
                att.masked_path = None
                att.masked_error = "原件不存在，无法生成脱敏副本"
                continue
            copy_outcome = deidentify.make_masked_copy(
                stored,
                masked_dir,
                att.filename,
                redact_fn=redact_fn,
                convert_fn=convert_fn,
                soffice_path=soffice_path,
            )
            att.masked_path = str(copy_outcome.path) if copy_outcome.path else None
            att.masked_error = copy_outcome.error or None
            if copy_outcome.status == deidentify.STATUS_FAILED:
                result.notes.append(f"附件 {att.filename} 的脱敏副本生成失败：{copy_outcome.error}")
            elif copy_outcome.status == deidentify.STATUS_SKIPPED:
                result.notes.append(f"附件 {att.filename}：{copy_outcome.error}")
        if not cfg.redact_enabled:
            result.notes.append(
                "脱敏开关已关闭：本次未生成附件脱敏副本，请勿把原件提交给云端模型或在线 Agent"
            )
        session.commit()

        task.redaction_count = total_redactions
        result.redaction_count = total_redactions

        # ---- 2) 三阶段调用 ----
        # 本地模型送原文、云端模型送脱敏文本（两条通道在此分叉，别在这里反转）
        material_texts = raw_texts if use_raw else masked_texts
        material = build_material_text(attachments, material_texts)
        previous: list[str] = []

        # 法规库只对 legal_basis 阶段有用。路径来自后台配置（法规库是外部共用资源），
        # **后台配置优先，环境变量 LDR_LAW_MD_DIR 只作兜底**（容器/CI 里不想写库时用）。
        # 反过来（环境变量优先）会让后台的目录选择器看起来「只读」：选了、存了，却不生效。
        # 两者都没有或目录无索引时返回空字典，引用会统一标注"待核实"，不会假装已核验。
        from app import settings as app_settings

        db_law_dir = Path(cfg.law_md_dir.strip()) if (cfg.law_md_dir or "").strip() else None
        law_dir = db_law_dir or app_settings.law_md_dir()
        law_docs: dict[str, law_index.LawDoc] = {}
        if law_dir is None:
            result.notes.append(
                "未配置法规库位置，法条引用无法核验，报告中全部标注待核实；"
                "请在「后台 → 全局配置 → 法规库」设置法规库目录"
            )
        else:
            law_docs = law_index.load_index(law_dir)
            if not law_docs:
                result.notes.append(
                    f"法规库不可用（{law_dir}）：目录不存在或缺少 _index.json，"
                    "法条引用无法核验，报告中全部标注待核实"
                )

        for stage in STAGES:
            stage_index = STAGES.index(stage)
            percent = 20 + stage_index * 25
            set_progress(
                session,
                task,
                models.PROGRESS_STAGE,
                percent,
                models.STAGE_PROGRESS_TEXT.get(stage, f"正在分析：{stage}"),
            )

            tpl = prompts.get(stage)
            if tpl is None or not tpl.enabled:
                out = StageOutput(stage=stage, title=stage, ok=False, error="该阶段提示词已禁用或缺失")
                out.markdown = f"> 该阶段已禁用，未执行（{stage}）"
                result.stages.append(out)
                result.notes.append(f"阶段 {stage} 已禁用，报告中标注为未执行")
                continue

            user_body = material
            if previous:
                user_body = (
                    material
                    + "\n\n=== 前序阶段结果 ===\n"
                    + "\n\n".join(previous)
                )

            # 立场写进 system 提示词（运行期拼接，不写回库）：后台提示词模板是全局的，
            # 立场是每个任务各自的属性，拼在这里才能做到「不同任务不同立场」。
            system_prompt = tpl.content + "\n\n" + (
                stance_mod.strategy_prompt_block(task_stance)
                if stage == STAGE_STRATEGY
                else stance_mod.prompt_block(task_stance)
            )

            fitted = budget_mod.fit_to_budget(
                system_prompt, user_body, model_cfg.context_window, model_cfg.max_tokens
            )
            for note in fitted.notes:
                result.notes.append(f"[{stage}] {note}")

            messages = build_messages(system_prompt, fitted.text, image_paths if stage == STAGE_SUMMARIZE else None)
            call: LLMCallResult = call_llm_fn(
                messages,
                model=model_cfg.model,
                temperature=model_cfg.temperature,
                max_tokens=model_cfg.max_tokens,
                timeout=model_cfg.req_timeout,
            )

            # 输出被 max_tokens 截断时，JSON 必然残缺 → 必然解析失败。
            # 截面*之前*的内容是真实且有用的，所以重发一次并要更大的输出预算：
            # 放宽到上下文窗口的一半，但不超过原配置的 4 倍，避免个别服务端直接 400。
            if call.ok and call.truncated:
                retry_max = min(
                    max(model_cfg.max_tokens * 4, 4096),
                    max(int(model_cfg.context_window * 0.5), model_cfg.max_tokens),
                )
                if retry_max > model_cfg.max_tokens:
                    result.notes.append(
                        f"[{stage}] 输出被 max_tokens={model_cfg.max_tokens} 截断（finish_reason=length），"
                        f"已用 {retry_max} 重试一次"
                    )
                    retried: LLMCallResult = call_llm_fn(
                        messages,
                        model=model_cfg.model,
                        temperature=model_cfg.temperature,
                        max_tokens=retry_max,
                        timeout=model_cfg.req_timeout,
                    )
                    if retried.ok:
                        call = LLMCallResult(
                            ok=True,
                            content=retried.content,
                            raw=retried.raw,
                            prompt_tokens=call.prompt_tokens + retried.prompt_tokens,
                            completion_tokens=call.completion_tokens + retried.completion_tokens,
                            model=retried.model,
                            elapsed_ms=call.elapsed_ms + retried.elapsed_ms,
                            finish_reason=retried.finish_reason,
                        )

            if not call.ok:
                out = StageOutput(
                    stage=stage, title=tpl.title, ok=False, error=call.error, tokens=call.total_tokens
                )
                out.markdown = f"> 本阶段调用失败：{call.error}"
                result.stages.append(out)
                result.tokens_used += call.total_tokens
                session.add(
                    models.Report(
                        task_id=task_id,
                        stage=stage,
                        raw_json=None,
                        markdown=out.markdown,
                    )
                )
                session.commit()
                continue

            parsed, parse_err = parse_json_loose(call.content)
            if stage == STAGE_STRATEGY:
                markdown = _render_strategy_for_stance(parsed, call.content, task_stance)
            else:
                markdown = RENDERERS[stage](parsed, call.content)
            # legal_basis 额外过一遍法规库核验，把"模型自报"换成"库中有据"
            if stage == STAGE_LEGAL_BASIS and not parse_err:
                verified_items, verify_notes = verify_legal_items(parsed, law_docs)
                if verified_items:
                    markdown = _render_legal_verified(
                        parsed, call.content, verified_items, with_party_view=both_stance
                    )
                    result.notes.extend(verify_notes)
                elif both_stance:
                    # 一条都没核验上（法规库未建立/模型没给 laws）时，双方对照块同样要渲染出来，
                    # 否则「双方立场」在报告里就只剩一句立场备注了。
                    markdown += _render_legal_by_party(parsed)
            if parse_err:
                if call.truncated:
                    # 截断和"模型不听话"是两回事，必须说清楚原因与处置办法
                    reason = (
                        f"模型输出被 max_tokens={model_cfg.max_tokens} 截断（finish_reason=length），"
                        "JSON 在截断处残缺，未能解析"
                    )
                    hint = "请在「模型配置」把该模型的最大输出 token 调大（建议 8192 以上），或减少一次提交的附件数量。"
                else:
                    reason = f"模型输出未能解析为 JSON（{parse_err}）"
                    hint = "以下为原文，请人工核对。"
                result.notes.append(f"[{stage}] {reason}，已降级为纯文本展示")
                markdown = f"> ⚠️ {reason}，已降级为纯文本展示。{hint}\n\n" + call.content.strip()
            out = StageOutput(
                stage=stage,
                title=tpl.title,
                ok=True,
                content=call.content,
                parsed=parsed,
                markdown=markdown,
                raw_json=call.raw,
                tokens=call.total_tokens,
            )
            result.stages.append(out)
            result.tokens_used += call.total_tokens
            previous.append(f"## {tpl.title}\n{markdown}")
            session.add(
                models.Report(
                    task_id=task_id,
                    stage=stage,
                    raw_json=call.raw or None,
                    markdown=markdown,
                )
            )
            session.commit()
            if sleep is not None:
                sleep(0)

        task.tokens_used = result.tokens_used
        task.llm_model = model_cfg.model

        # ---- 3) 结论文本 ----
        any_ok = any(s.ok for s in result.stages)
        failed_stages = [s for s in result.stages if not s.ok]
        if any_ok:
            result.ok = True
            if failed_stages:
                task.note = "部分阶段失败：" + "、".join(s.stage for s in failed_stages)
            set_progress(session, task, models.PROGRESS_FINISHED, 100, "已完成")
        else:
            result.ok = False
            result.error = "全部阶段均失败：" + "；".join(f"{s.stage}: {s.error}" for s in failed_stages)
            task.error = result.error
            set_progress(session, task, models.PROGRESS_FINISHED, 100, "失败：全部阶段均失败")
        session.commit()
        return result
    except Exception as exc:  # noqa: BLE001 - 兜底，任何异常都要变成失败结果而不是线程崩溃
        try:
            session.rollback()
        except Exception:  # noqa: BLE001
            pass
        # 尽力把进度标成失败，避免页面一直转圈
        try:
            task = session.get(models.Task, task_id)
            if task is not None:
                set_progress(session, task, models.PROGRESS_FINISHED, 100, f"失败：{type(exc).__name__}")
        except Exception:  # noqa: BLE001
            pass
        return PipelineResult(ok=False, error=f"流水线异常：{type(exc).__name__}: {exc}", stages=result.stages)
    finally:
        session.close()
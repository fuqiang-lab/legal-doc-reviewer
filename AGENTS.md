# AGENTS.md — 项目约定

本文件是开发约定的唯一入口，任何改动都必须遵守。需求与设计以 `DEVELOPMENT_PLAN.md` 为准。

## 1. 外部 IO 全部可注入

`call_llm_fn`、`convert_fn`、`soffice_path`、`sleep`、`run_fn` 等都必须能由调用方传入假实现，
保证测试**离线可跑、不消耗真实 token**。任何写死的外部调用都是缺陷。

## 2. 纯函数不得引入 DB / 网络依赖

`app/services/redact.py`、`app/services/redact_rules.py`、`app/services/pinyin.py`、
`app/services/budget.py` 只能有标准库依赖（`re` / `dataclasses` / `pathlib`）与纯 Python 的
`pypinyin`（拼音首字母转换，已固定版本），**不得引入 DB / 网络依赖**，必须可以直接单测。

## 3. 两条数据通道：模型运行位置决定脱敏（红线）

```
原件 ──┬─► 抽取原文 ──► 本地模型分析（runtime=local）→ 三步报告（给用户看，含真实姓名）
       ├─► 脱敏文本 ──► 云端模型分析（runtime=cloud）→ 三步报告（化名）
       └─► 脱敏副本 ──► 用户提交给云端模型 / 在线 Agent
```

- **`runtime == cloud` 时原文绝不进入请求体**，测试逐个请求体断言；**`runtime == local`
  （内网自建模型）允许原文**——原文不出本机。未标注/非法值一律按 `cloud` 处理（fail-safe）。
- `ExtractedText.text_masked` **只存脱敏后文本**；原文只存在于本次运行的 `raw_texts` 内存字典，
  **用完即弃、绝不落库**（即便是本地模型通道）。
- **每个附件都要生成脱敏副本**（`Attachment.masked_path`，文件名 `xxx.masked.docx`），
  供用户提交云端。生成失败/图片无法脱敏必须写 `masked_error`，不许静默。
- 后台「脱敏开关」关闭时**不生成**脱敏副本（避免产出"名为脱敏、实为原文"的文件），并留痕。
- **人名、公司名按拼音首字母替换**（张三 → `ZS`、华南公司 → `HNGS`；首字母相同的不同主体
  追加 `_A` / `_B` 区分），角色词（原告/被告/…）原样保留。实现见 `app/services/pinyin.py`；
  此约定必须同时出现在 README 与后台页面。
- 三步报告一律**不做二次脱敏**：脱敏发生在送入模型之前，结果页与导出原样展示。

## 4. 不静默丢弃数据

附件解析失败 / 内容为空 / 因模型不支持而跳过 / 正文被截断 / 原件缺失，
都必须在数据模型留痕（`extract_status`、`extract_error`、`Task.note`）并在报告显眼位置说明。
导出时原件缺失写 `.MISSING.txt`。

## 5. 测试绝不碰真实 `data/`

`tests/conftest.py` 在导入 `app` 之前设置 `LDR_DATA_DIR` 指向临时目录，每条测试再用 `tmp_path` 沙箱化。
新增测试同样不得读写真实 `data/`。

## 6. 中文注释与用户可见文案

使用者是中文用户：注释、日志、页面文案、错误提示都用中文。

## 7. 敏感字段必须走 `crypto.encrypt`

API Key 等敏感字段一律 Fernet 加密后入库，页面上只显示掩码。
**不新增硬编码密钥或默认口令**；后台口令首次启动随机生成并打印到终端。

## 8. 新增表列必须写进幂等迁移

只改 `models.py` 不会给已有库补列。必须在 `app/database.py` 的 `MIGRATIONS` 里追加
`(版本号, SQL 元组)`，并保证重复执行安全（`ALTER TABLE` 前用 `PRAGMA table_info` 判断）。

## 9. 反幻觉约束不可删除

`legal_basis` 阶段提示词必须保留「引用须给出法律名称 + 条文号 + 来源；无法确认的必须标注『待核实』」。
修改提示词模板时不得删除该约束。

## 10. 提交前必做的验证

```powershell
.\.venv\Scripts\python.exe -m pytest tests -q
.\.venv\Scripts\python.exe run.py check
.\.venv\Scripts\python.exe scripts\e2e_demo.py
```

三条全绿才允许交付；任何一条没跑过，不得报告为通过。

## 11. 端口

默认 **8030**（8020/8021 已被其他项目占用）。监听 `0.0.0.0` 以便局域网访问，启动时打印局域网 IP。

## 12. PDF 库

统一使用 `import pymupdf`，**不要用已弃用的 `import fitz`**。
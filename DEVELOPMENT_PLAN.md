# 法律文档分析系统 — 开发方案

> 本文档是项目的**唯一事实来源**。新会话做开发时，先读完本文，再按「六、实施顺序」逐步推进。
> 文档中所有"已实测"标记都来自方案阶段在本机的真实运行结果，未实测的已明确标注。

---

## 〇、项目定位

局域网内网使用的**法律文档智能分析系统**。用户上传法律相关文件（起诉状、判决书、合同、证据材料等），由大模型完成结构化分析，产出：

1. **案情分析报告**（摘要 / 争议焦点 / 时间线 / 关键事实）
2. **法规整理**（案件涉及的法律规定，逐条给出来源与条文号）
3. **应诉思路**（抗辩要点 / 举证方向 / 风险提示）

核心约束：**文件在送入 LLM 之前必须脱敏**，当事人的身份证号、手机号等敏感信息不得离开本机。

---

## 一、技术栈（已实测确认）

| 项 | 选型 | 实测结论 |
|---|---|---|
| 语言 | Python 3.14.5 | 本机 `C:\Program Files\Python314\python.exe` |
| Web | FastAPI 0.139.0 + Uvicorn 0.50.2 | 已安装可导入 |
| ORM | SQLAlchemy | **实测装到 2.1.9 并跑通 ORM 增删查** |
| 数据库 | SQLite（WAL + busy_timeout=30s） | 已验证可用 |
| 模板 | Jinja2 3.1.6 + 原生 JS | 已安装 |
| HTTP | httpx 0.28.1 | 已安装 |
| PDF | PyMuPDF 1.28.2 | 已安装，`import fitz` 工作（**建议改用 `import pymupdf`，`fitz` 已弃用**） |
| DOCX | python-docx 1.2.0 | 已安装 |
| 图片 | Pillow 12.3.0 | 已安装 |
| 测试 | pytest 9.1.1 | 已安装 |
| 老式 .doc | LibreOffice 26.8.3.1（winget 可装） | **本机未安装**，需执行 `winget install --id TheDocumentFoundation.LibreOffice -e` |

**已决策事项（用户明确选择，不要更改）：**

- ✅ 技术栈用 Python + FastAPI（不用 Go）
- ✅ `.doc` 处理**只走 LibreOffice**，不做 WPS COM / 纯文本兜底

---

## 二、需求 → 设计映射

| # | 用户需求 | 设计决策 | 落点 |
|---|---|---|---|
| 0 | 上传法律文件 → LLM 分析 → 报告 + 法规整理 + 应诉思路；文件脱敏 | 三阶段提示词流水线；**脱敏在入库前完成** | `services/pipeline.py`、`services/redact.py` |
| 1 | 局域网 Web、多用户提交、顺序执行、可配并发 | 单一 `QueueWorker` 线程 + `ThreadPoolExecutor(max_workers=N)` | `services/queue_worker.py` |
| 2 | 上传页支持 doc/docx/pdf/图片 | 拖拽多文件表单 | `routes/submit.py` |
| 3 | 后台配提示词、LLM API、模型参数；导出任务记录 | `PromptTemplate` / `LLMSettings` 表 + ZIP 导出 | `routes/admin.py`、`routes/export.py` |
| 4 | 局域网用户免登录提交；后台按任务记录、不区分用户 | 提交/结果页**无认证**；后台配置页**单口令 + Session** | `middleware/auth.py` |
| 5 | 结果列表 + 详情 | `/results` 列表、`/results/{id}` 详情 | `routes/results.py` |
| 6 | 提交时选择分析立场（代表甲方 / 代表乙方 / 双方分别分析），后续分析以此为准 | `Task.stance` + 运行时注入提示词的立场段 + `by_party` 双方视角 | `services/stance.py`、`services/pipeline.py` |

### 2.1 两条数据通道（模型运行位置决定脱敏，关键红线）

```
原件 ──┬─► 抽取原文 ──► 本地模型分析（runtime=local）→ 三步报告（给用户看，含真实姓名）
       ├─► 脱敏文本 ──► 云端模型分析（runtime=cloud）→ 三步报告（化名）
       └─► 脱敏副本 ──► 用户提交给云端模型 / 在线 Agent 继续处理
```

**背景变更（用户明确决定）**：三步分析改用**内网本地模型**，数据不出本机，因此**允许原文**；
脱敏的目的从「防止分析时外传」转为「产出一份可以交给云端 Agent 的附件副本」。

**规则**：

- `ModelConfig.runtime`：`local` → 原文；`cloud` → 脱敏文本。**未标注/非法值一律按 `cloud`**
  （fail-safe：拼错不会导致原文外传）。迁移时历史模型统一置为 `cloud`。
- `ExtractedText` **永远只存脱敏文本**；原文只存在于 `run_pipeline` 的内存字典 `raw_texts`，
  用完即弃、不落库——即便是本地模型通道。
- 三步报告**不做二次脱敏**，结果页与导出原样展示。
- **每个附件生成脱敏副本**（`Attachment.masked_path`，`data/attachments/{id}/masked/*.masked.*`），
  实现在 `app/services/deidentify.py`：docx 逐段落/表格/页眉替换；PDF 抹除文字层；
  `.doc` 走 LibreOffice；图片不做 OCR → 原样复制并在 `masked_error` 标注「需人工遮挡」。
- 后台关闭脱敏开关时**不生成**脱敏副本（避免"名为脱敏、实为原文"），并留痕。

脱敏规则（后台可增删）：

- 身份证号、手机号、银行卡号、统一社会信用代码、车牌号、邮箱、详细地址
- 每处替换为**带序号的占位符**，如 `[身份证#1]`、`[手机号#2]`
- 替换记录写入 `RedactionRecord`，供详情页展示"共脱敏 7 处"

**已变更**：人名、公司名改为**按拼音首字母脱敏**（张三 → `ZS`、华南公司 → `HNGS`；
首字母相同的不同主体追加 `_A` / `_B` 区分，角色词保留）。原设计「不做替换」以保护法律语义，
现改为保留句子结构与角色词、只隐去名称本体，兼顾隐私与可读性。实现见 `app/services/pinyin.py`。

### 2.2 并发与"顺序"的统一

需求写的"顺序提交给 LLM 执行（可以设置并发数量）"，实现为：**任务按 FIFO 出队**，**同时在跑的数量受 `max_workers` 限制**。

- `max_workers=1` → 严格串行
- `max_workers=4` → 最多 4 个并发

两种诉求是同一机制的两个取值，不需要两套代码。

**用线程池而非 asyncio**：文档解析（PyMuPDF / python-docx / LibreOffice 子进程）全是阻塞 IO，放线程池比塞进事件循环更简单可靠。

### 2.3 三阶段提示词

| 阶段 | key | 输出内容 | 可配 |
|---|---|---|---|
| 1. 文件分析 | `summarize` | 摘要、争议焦点、时间线、关键事实 | ✅ |
| 2. 法规整理 | `legal_basis` | 案件涉及的法律规定（条文 + 来源） | ✅ |
| 3. 应诉思路 | `strategy` | 抗辩要点、举证方向、风险点 | ✅ |

**反幻觉硬性要求**：`legal_basis` 阶段提示词必须强制「引用须给出法律名称 + 条文号 + 来源；无法确认的必须标注『待核实』」。宁可标注不确定，**绝不允许编造法条**。

#### 分析立场（提交页选择，三个阶段都以它为准）

| 取值 | 页面文案 | 行为 |
|---|---|---|
| `party_a` | 代表甲方 | 只写甲方的主张/抗辩/举证/风险；法规说明每条对甲方有利还是不利 |
| `party_b` | 代表乙方 | 同上，服务对象换成乙方 |
| `both`（默认） | 双方立场分别分析 | 甲乙各一套思路分开写；法规按「对甲方有利 / 对乙方有利 / 双方均相关」归类 |

- **立场存在 `Task.stance`**，提交时定，提交后不可改；历史任务（迁移前）与非法值一律按 `both`。
- **运行时拼进 system 提示词**（`services/stance.py` 的 `prompt_block` / `strategy_prompt_block`），
  **不写回** `prompt_template` 表：后台模板是全局的，立场是每个任务的属性。
- 双方立场靠结构化字段落地，而不是只写在提示词里：
  - `legal_basis` 多输出 `by_party: [{law_name, article, favor, note}]`，`favor` 落三档，
    认不出的归「未标注」而不是丢弃；
  - `strategy` 多输出 `by_party: {party_a: {...}, party_b: {...}}`；
  - 报告据此渲染双方对照块。**模型没给这些字段时明说没给**（降级留痕），不静默当成两套思路。
- 单方立场的报告**不出现**对方的成套思路：用户没选的立场不应混进结论。
- `summarize` 多输出 `stance_note`（材料没写「甲方/乙方」时，模型如何把原告/被告对应到甲乙方），
  在报告「立场对应」一栏展示，便于人工校验立场选得对不对。
- 立场在备注（`Task.note`）、详情页、列表页、`tasks.json`、合并/单阶段导出里都标出。

### 2.4 图片与扫描件

- 多模态模型（`model_type=multimodal`）→ 图片 base64 进 `image_url` 字段
- 纯文本模型 + 图片附件 → 该附件标记 `extract_status=skipped`，理由写入 `extract_error`，**并在报告中显式说明"因模型不支持图像，N 个图片附件未参与分析"**
- **禁止**假装分析过（对齐「不静默丢数据」约定）

### 2.5 .doc 处理

`soffice --headless --convert-to docx` 子进程转换后再走 python-docx。

- 缺失 LibreOffice 时：该附件 `extract_status=failed`，`extract_error="缺少 LibreOffice，无法解析 .doc"`
- **任务继续处理其余文件**，最终状态仍可为 `done`
- 详情页红字提示

---

## 三、目录结构

```
D:\Coding\legal-doc-reviewer\
├── AGENTS.md                 # 项目约定
├── DEVELOPMENT_PLAN.md        # 本文件
├── README.md
├── pyproject.toml
├── run.py                    # start / stop / status / check / test / db-init
├── app/
│   ├── __init__.py
│   ├── main.py               # FastAPI 入口 + 中间件链 + 路由注册
│   ├── settings.py           # 路径常量、端口、版本
│   ├── database.py           # 引擎 + WAL + user_version 幂等迁移
│   ├── models.py             # 数据模型
│   ├── crypto.py             # Fernet 加密 API Key
│   ├── auth.py               # 后台单口令 Session 认证中间件
│   ├── flash.py              # flash 消息（可选）
│   ├── services/
│   │   ├── __init__.py
│   │   ├── extract.py        # docx/pdf/doc/image → text（工具路径可注入）
│   │   ├── deidentify.py     # 附件 → 脱敏副本（供云端 Agent，纯文件转换）
│   │   ├── redact.py         # 脱敏（纯函数，无 IO）
│   │   ├── budget.py         # token 预算与优先级截断
│   │   ├── llm_client.py     # OpenAI 兼容调用（call_llm_fn 可注入）
│   │   ├── pipeline.py       # 三阶段编排（call_llm_fn 可注入）
│   │   ├── queue_worker.py   # FIFO + 线程池
│   │   └── exporter.py       # ZIP 导出
│   └── routes/
│       ├── __init__.py
│       ├── submit.py
│       ├── results.py
│       ├── admin.py
│       └── export.py
├── templates/
│   ├── base.html
│   ├── submit.html
│   ├── results.html
│   ├── result_detail.html
│   └── admin/
│       ├── login.html
│       ├── settings.html
│       └── prompts.html
├── static/css/style.css
├── tests/
│   ├── conftest.py
│   ├── test_redact.py
│   ├── test_budget.py
│   ├── test_extract.py
│   ├── test_pipeline.py
│   ├── test_queue.py
│   └── test_web.py
├── scripts/
│   └── e2e_demo.py           # 端到端演练（假 LLM）
└── data/                     # db / attachments / temp（gitignore）
```

---

## 四、数据模型

```
Task            id, title, status(pending/running/done/failed),
                created_at, started_at, finished_at, error,
                llm_model, tokens_used, redaction_count,
                client_ip, note, stance(party_a/party_b/both ← 分析立场)
Attachment      id, task_id, filename, stored_path, size, mime,
                extract_status(ok/empty/failed/skipped),
                extract_error, page_count, char_count,
                masked_path, masked_error        ← 脱敏副本（供云端）
ExtractedText   id, attachment_id, text_masked   ← 只存脱敏后文本
RedactionRecord id, task_id, kind, placeholder, origin_snippet(截断至20字)
PromptTemplate  id, key(summarize/legal_basis/strategy, unique), title, content, enabled
LLMSettings     单行(id=1): api_url, api_key_encrypted, model, model_type(text/multimodal),
                context_window, max_tokens, temperature, max_workers, redact_enabled,
                store_original, req_timeout
ModelConfig     id, name, api_url, api_key_encrypted, model, model_type,
                runtime(local/cloud ← 决定读原文还是脱敏文本), context_window,
                max_tokens, temperature, req_timeout, is_active
Report          id, task_id, stage, raw_json, markdown
```

**单行配置表用 `id=1` 约束**：避免"多份配置谁生效"的歧义（参照项目 `LLMConfig.is_active` 多行方案的历史包袱）。

**索引**：`Task.status`、`Task.created_at`、`Attachment.task_id`。

---

## 五、验收标准（可执行、可取证）

| # | 验收项 | 判定方式 |
|---|---|---|
| A1 | 环境自检通过 | `python run.py check` 退出码 0，输出 PyMuPDF / python-docx / LibreOffice 状态 |
| A2 | 单测全绿 | `python -m pytest tests -q` 全通过 |
| A3 | 脱敏有效性 | 单测：身份证/手机号/银行卡样本 → 输出不含原串，占位符与记录一致 |
| A4 | 上传与解析 | 上传 docx + pdf + png → 任务完成，附件状态符合预期 |
| A5 | 并发可控 | `max_workers=1` 两任务时间不重叠；`=2` 重叠。**用假 LLM（sleep 1s）验证** |
| A6 | 结果页 | `/results` 每任务一行；点进详情见三阶段报告与附件列表 |
| A7 | 后台可配 | 改提示词后新任务使用新提示词（断言请求体含新关键字） |
| A8 | 导出 | ZIP 含 `tasks.json` + 报告 md + 附件原件，可正常解压 |
| A9 | .doc 路径 | 装 LibreOffice 则 `ok`；未装则该附件 `failed` 且任务仍 `done`，详情页有提示 |
| A10 | 附件脱敏副本 | 每个附件在 `data/attachments/{id}/masked/` 生成 `*.masked.*`；副本内无原始证件号/姓名；`/export/task/{id}/masked` 可打包下载；未能生成的附件在 `masked_error` 与 `脱敏说明.txt` 中列明 |
| A11 | 分析立场 | 单测：三种立场的提示词都带且只带对应立场段；`both` 报告出现甲乙两套思路，`party_a` 报告不出现乙方思路；提交页有选项、提交值落库、非法值收敛为 `both`；列表/详情/导出都标出立场。`e2e_demo.py` 的 A11 另断言演示任务的每个请求体都带立场说明 |

**A5 / A7 / A9 全部使用可注入的假 LLM 与假转换器**，不消耗真实 token，可离线跑。

---

## 六、实施顺序（每步独立验证）

每一步完成后**必须跑对应验证并把命令+输出贴进汇报**，不许"没跑过就说通过"。

| 步 | 内容 | 验证 | 对应验收 |
|---|---|---|---|
| 1 | pyproject + `run.py check` + 空 FastAPI 能起 | `python run.py check`；访问 `/health` | A1 |
| 2 | `redact.py` + `budget.py` + 单测 | `pytest tests/test_redact.py tests/test_budget.py -q` | A3 |
| 3 | `extract.py` + 构造测试文件单测 | `pytest tests/test_extract.py -q` | A4 部分 |
| 4 | `models.py` + 迁移 + `pipeline.py`（假 LLM） | `pytest tests/test_pipeline.py -q` | — |
| 5 | `queue_worker.py` + 并发测试 | `pytest tests/test_queue.py -q` | A5 |
| 6 | 提交页 / 结果页 / 详情页 | `pytest tests/test_web.py -q` + 手工上传 | A4、A6 |
| 7 | 后台配置页 + 提示词 + 导出 | 手工 + 单测 | A7、A8 |
| 8 | `scripts/e2e_demo.py` 端到端 | `python scripts/e2e_demo.py` | A1–A9 |

**依赖关系**：步骤 2、3 是纯函数/纯解析层，不依赖数据库，**优先完成**，能最早锁定正确性基础。

---

## 七、复用参照项目的经验（已验证的做法）

参照：`D:\Coding\legal-mail-router`（同一作者、同域项目）。以下模式**直接借鉴**：

1. **`prompt_budget.py` 的中文 token 标定**：`CHARS_PER_TOKEN = 0.85`，来自 10000 字真实中文语料实测。宁可高估 token 也不能低估，否则请求超窗。原注释说明旧系数 1.5 会把 token 低估 1.83 倍。
2. **优先级截断**：附件优先丢（按附件边界整块丢）→ 正文从尾部截 → **提示词模板永不裁剪**。
3. **上下文窗口探测四层降级**：查已知模型表 → 模型名关键词（`128k`/`1m`）→ `/v1/models` 接口 → 默认值。
4. **JSON 容错解析**：补尾逗号、转义未转义换行、提取 JSON 片段。
5. **SQLite 配置**：`PRAGMA journal_mode=WAL` + `foreign_keys=ON` + `busy_timeout=30000`。
6. **`PRAGMA user_version` 做 schema 版本**，`init_db()` 里幂等 `ALTER TABLE` 补列（`create_all()` 不会给已存在的表加字段）。
7. **UI 结构**：侧边栏 + 主内容区 + toast + CSRF meta 注入。

**不要复用**：`legal-mail-router` 的邮件语义模型（`EmailLog` 等）与其同步内联处理逻辑——本项目是队列驱动的多任务系统，生命周期模型不同。

---

## 八、风险与应对

| 风险 | 影响 | 应对 |
|---|---|---|
| 真实 LLM 吐非 JSON | 解析失败 | 容错解析 + 失败降级为纯文本报告并标注 |
| 长文档超上下文 | 400 或静默截断 | budget 按优先级截断，报告注明"已截断 X 字" |
| 局域网无认证被滥用 | 乱提交 | 提交端**限流**（IP + 分钟）+ 文件数/大小上限；后台口令独立 |
| 脱敏漏项 | 隐私外泄 | README 明确「规则脱敏不是银弹」，人名/公司名按拼音首字母化名但非常规表述可能漏替，敏感件可关存盘 |
| LibreOffice 子进程中文路径 | 乱码 | 固定 `-env:UserInstallation` 隔离 profile；路径用 `pathlib`，显式 UTF-8 |
| API Key 明文 | 泄露 | Fernet 加密，密钥存 `data/.encryption_key`，**gitignore**，跨机器必须一起复制 |

---

## 九、项目约定（写入 AGENTS.md）

1. **外部 IO 全部可注入**：`call_llm_fn`、`convert_fn`、`sleep` 等，保证测试离线可跑
2. **纯函数不得引入 DB / 网络依赖**：`redact.py`、`budget.py` 必须可直接单测
3. **不静默丢弃数据**：解析失败/截断/跳过必须在数据模型留痕，并在报告中说明
4. **测试绝不碰真实 `data/`**：`conftest.py` 用环境变量把 DB / 附件目录指向临时路径
5. **中文注释与用户可见文案**（使用者是中文用户）
6. **敏感字段必须走 `crypto.encrypt`**，不新增硬编码密钥/默认口令
7. **新增表列必须写进幂等迁移**，不能只改 `models.py`

**验证命令（提交前必做）：**

```powershell
python -m pytest tests -q
python run.py check
python scripts/e2e_demo.py
```

---

## 十、端口与网络

- 默认端口 **8030**（8020 已被 `legal-mail-router` 占用，8021 已被他进程监听）
- 监听 `0.0.0.0` 以便局域网访问
- 启动时打印本机所有可用局域网 IP，方便告诉同事访问地址

---

## 十一、交付时的必要说明

README 必须写清：

1. **脱敏能力边界**：正则规则覆盖证件/电话/卡号等结构化信息；人名、公司名按拼音首字母化名
   （首字母相同加 `_A`/`_B`），非常规表述可能漏替；不能替代人工审核
2. **API Key 迁移**：跨机器必须复制 `data/.encryption_key`，否则已存 Key 解不开
3. **`.doc` 依赖**：需 LibreOffice，`winget install --id TheDocumentFoundation.LibreOffice -e`
4. **模型选择**：纯文本模型无法读图片，需 `model_type=multimodal` 才能分析扫描件
5. **免责声明**：输出为辅助分析结果，不构成法律意见

---

## 十二、导出：只保留一个按钮

详情页**只有一个导出入口**：「导出本任务数据（ZIP）」（`/export/task/{id}`，全部任务为 `/export/zip`）。
包内是**三个固定目录**，报告只出 `.docx`，不再输出各阶段 Markdown：

| 目录 / 文件 | 内容 | 说明 |
|---|---|---|
| `1附件原文/` | 上传原件（沿用原文件名） | 含未脱敏信息，只在本地用 |
| `2分析报告/任务分析报告.docx` | 三步分析合并的 Word | **必须产出**：与列表页「导出」按钮同源（标题分级、附件清单、免责声明） |
| `3脱敏附件/` | `xxx.masked.xx` 脱敏副本 | 可提交给云端模型 / 在线 Agent |
| `导出说明.txt` | 包内构成、未包含的附件及原因 | 根目录 |
| `tasks.json` | 任务 / 附件 / 报告 / 脱敏记录 | 根目录（含三阶段 Markdown 原文，供工具链使用） |

- 多个任务同包导出（`/export/zip`）时，三个目录下各加一层 `task_<编号>/`。
- 原件与脱敏件**分目录**存放：外发只取 `3脱敏附件/`，不会因为"只有一个包"而误发原件。
- 附件名做路径穿越净化（只取文件名部分），缺原件写 `.MISSING.txt`、读取失败写 `.READ_ERROR.txt`。
- 任务还没有分析结果时包里没有 `.docx`，`导出说明.txt` 写明「分析报告：未包含（原因）」；
  渲染异常写 `.ERROR.txt`，都不阻断其余内容导出，也不静默省略。
- 单阶段 Markdown 仍可按需从详情页「导出本阶段 .md」或 `/export/task/{id}/{stage}.md` 取。
- `/export/task/{id}/masked`（只含脱敏件 + 报告、不含原件）保留为**接口级兜底**，界面不再给按钮；
  单件下载仍走附件表的「下载脱敏件」。



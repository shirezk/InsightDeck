# 洞察台 InsightDeck

> 本地优先的多平台用户洞察工作台：把散落在评论区的公开讨论，整理成**有原文证据、可回溯、可导出**的研究报告。

**洞察台 InsightDeck** 是一个运行在本机的 **Web + CLI** 研究工具。输入一个关键词，它会按优先级尝试多个只读数据源采集公开笔记与评论，完成清洗、去重、脱敏与质量评估，再通过受约束的 LLM 流水线抽取痛点、主题、口碑与机会，最终生成带证据引用和局限说明的结构化报告。

项目当前以个人本地研究为主要场景：**只读、低频、单机单用户**，数据默认保存在本机 SQLite，不对外提供服务。为了兼容已有安装方式，Python 包名、CLI 命令和便携版可执行文件仍保留为 `xhs_insight` / `xhs-insight`，界面与导出品牌名称已升级为「洞察台 InsightDeck」。

---

## 目录

- [核心能力](#核心能力)
- [架构与技术栈](#架构与技术栈)
- [快速开始](#快速开始)
- [配置说明](#配置说明)
- [数据源说明](#数据源说明)
- [分析模板](#分析模板)
- [自动分块、费用预估与计价](#自动分块费用预估与计价)
- [报告中心与历史版本](#报告中心与历史版本)
- [订阅监控、对比与效果评估](#订阅监控对比与效果评估)
- [CLI 命令](#cli-命令)
- [HTTP API 概览](#http-api-概览)
- [目录结构](#目录结构)
- [数据与隐私边界](#数据与隐私边界)
- [测试与质量](#测试与质量)
- [Windows 便携版构建](#windows-便携版构建)
- [已知限制](#已知限制)
- [常见问题](#常见问题)
- [免责声明](#免责声明)

---

## 核心能力

### 1. 多平台只读采集与降级链

- 支持小红书、B站、微博、抖音、知乎等平台的公开笔记与评论采集。
- 每个平台可独立启用、独立设置配额与质量门槛；多平台任务按平台分别采集与评估。
- 数据源异常时按策略自动降级：超时、限流、登录失效、验证码、策略拦截分别处理，不会因为单个平台失败而丢失其他平台结果。
- 支持手动导入 CSV / JSON / TXT 或粘贴文本作为兜底，不要求所有平台都接通自动源。
- 内置本地演示模式：合成样例数据 + 规则分析器，不需要任何 API Key 即可体验完整流程。

### 2. 清洗、脱敏与质量门槛

- 入库前对手机号、微信号、邮箱、身份证号、链接和 `@` 提及进行脱敏替换；作者标识使用加盐哈希。
- 去重、去噪、过滤无效文本，按平台评估样本量、评论率、有效文本、新鲜度等质量分项。
- 质量不达标时不会硬生成结论：会输出部分结果或统计型兜底报告，并在页面与报告中明确标注降级原因。
- 每条结论、痛点或口碑观点都要求附带原文片段与来源标识，引用需通过逐字校验，无法回溯的证据会被剔除。

### 3. 11 个内置分析模板

同一个关键词（或同一份已采集语料）可以复用生成不同类型的报告，无需重复采集：

| 模板标识 | 模板名称 | 典型用途 |
|---|---|---|
| `pain_point` | 痛点与机会报告 | 从评论中提取高频痛点、机会分与内容/产品选题方向 |
| `pitfall` | 避雷与踩坑报告 | 汇总品牌或产品被吐槽的坑点、触发场景与避坑建议 |
| `buying_compare` | 选购对比报告 | 按预算、场景、人群对比多个候选对象 |
| `reputation` | 品牌与单品口碑体检 | 分维度看正负口碑、争议点、平台分布与证据 |
| `faq` | FAQ 与购前问题库 | 从评论提问中整理购买前高频问题与答案要点 |
| `persona_journey` | 用户画像与购买路径 | 整理典型用户画像、使用场景、购买动机与决策路径 |
| `content_insight` | 内容选题与爆款拆解 | 拆解笔记选题角度、标题模式、内容结构与评论反馈 |
| `recommendation` | 好物与礼物推荐 | 按人群、场景、预算整理推荐清单与避坑提醒 |
| `voc` | 功能需求与 VOC 报告 | 整理功能需求、改进建议与用户原声（VOC） |
| `category_landscape` | 品类与竞品格局 | 对比品类内多个品牌的讨论声量、卖点与短板 |
| `monitoring` | 舆情监控与异动预警 | 对比历史周期，识别新出现的主题与异常变化 |

### 4. 自动分块、报告前费用预估

- 系统根据实际进入分析的语料自动拆分语料块，普通用户不再需要手工计算 token 预算。
- 生成报告前弹出方案确认：提供**快速 / 均衡 / 质量**三档，展示预计分块数、调用次数、覆盖比例与费用区间。
- 支持按 DeepSeek 官方价目估算：区分输入缓存命中/未命中、高峰/空闲时段，并在报告完成后按实际调用 token 对账。
- 详细参数与计价规则见下文[自动分块、费用预估与计价](#自动分块费用预估与计价)。

### 5. 报告中心与历史版本

- 报告以编辑式阅读页呈现，包含样本口径、分析方案、质量分项、数据源尝试、核心结论、证据、局限性与声明。
- 同一任务多次生成或重新分析时，旧报告不再被覆盖；`report_history` 保留全部版本，报告页可在“历史版本”菜单中切换、下载、打包和只读分享。
- 支持导出 Markdown / JSON / CSV / HTML / ZIP，支持打印或存为 PDF，以及生成只读分享页。
- 报告中心支持按关键词、模板、状态筛选与检索。

### 6. 监控、对比、评估与反馈

- **关键词库**：沉淀已研究关键词与历史任务，作为后续选题与复用入口。
- **订阅监控**：按固定间隔自动重跑关键词并生成新任务，支持通知 Webhook。
- **报告对比 / 趋势**：同一关键词不同时期的报告对比，查看主题增减与变化。
- **效果评估**：维护黄金集条目，对报告做覆盖率与一致性评估。
- **人工反馈**：对痛点或模板发现标记“有用 / 无用”，可导出反馈数据用于后续优化。
- **用量统计**：查看 LLM 调用次数、token、费用估算、缓存命中与实际时段对账。

### 7. 本地运行与便携打包

- 默认监听 `127.0.0.1:8000`，页面与 API 只在本机可访问。
- 支持 Windows 便携版构建（PyInstaller），产物包含可执行文件与运行依赖，不包含 `.env`、Cookie、数据库与报告。
- 可在页面中配置模型 API Key、数据源启停、限流/熔断参数与登录二维码；也可通过 `.env` 与 `config/config.yaml` 管理。

---

## 架构与技术栈

### 技术栈

| 层级 | 技术 |
|---|---|
| 语言与运行时 | Python 3.11+ |
| Web 服务 | FastAPI、Uvicorn、Jinja2、原生 JavaScript / CSS |
| 数据校验与模型 | Pydantic v2 |
| 存储 | SQLite（WAL 模式、内置 SQL 迁移 0001–0017） |
| HTTP / CLI | httpx、Typer、Rich |
| 数据采集 | 本机 MCP 进程、Playwright（系统 Edge/Chrome 持久化 Profile）、BeautifulSoup |
| LLM 接入 | OpenAI 兼容接口，默认 DeepSeek；支持主/备用模型与 JSON 修复 |
| 打包 | PyInstaller（Windows 便携版） |
| 测试 | pytest、pytest-asyncio、FastAPI TestClient |

### 处理流程

```mermaid
flowchart LR
    A[关键词 / 模板参数] --> B[任务编排]
    B --> C[多平台只读采集]
    C --> D[清洗 / 去重 / 脱敏 / 质量评估]
    D --> E{是否需要方案确认}
    E -->|是| F[快速 / 均衡 / 质量三档方案与费用预估]
    E -->|否| G[自动分块与预算推导]
    F --> G
    G --> H[LLM 分块抽取与证据校验]
    H --> I[聚类 / 汇总 / 模板聚合]
    I --> J[生成报告 Markdown / JSON / HTML / CSV]
    J --> K[报告中心 / 历史版本 / 导出 / 订阅通知]
```

核心模块职责：

- `orchestrator.py`：任务状态机、采集降级链、分析执行、报告生成、清理与通知。
- `adapters/`：各平台只读适配器、MCP 客户端、浏览器 worker、演示数据源。
- `pipeline/`：语料归一化、脱敏、质量门槛、自动分块规划、模板抽取与报告渲染。
- `analysis_templates/`：11 个分析模板的定义、输入参数校验与结果标签。
- `llm/`：OpenAI 兼容客户端、Prompt 模板、JSON 修复、token/费用记录。
- `resilience/`：错误分类、重试、熔断、限流、时间预算与任务截止控制。
- `storage/`：SQLite 迁移、Repository、备份与恢复。
- `web/`：FastAPI 页面/API 路由、Jinja2 模板与前端静态资源。

---

## 快速开始

### 环境要求

- Python **3.11+**
- 推荐 Windows 10/11；其他系统可运行 Web/CLI，浏览器采集依赖本机 Edge/Chrome
- 可选：Node.js 22+（仅在使用 OpenAny MCP 时需要）

### 安装

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e .
```

按需安装可选依赖：

```powershell
# 真实调用 MCP 数据源
.\.venv\Scripts\python.exe -m pip install -e ".[mcp]"

# 知乎 / 抖音本地浏览器采集
.\.venv\Scripts\python.exe -m pip install -e ".[browser]"

# 开发与测试
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
```

### 启动

```powershell
# 启动 Web 工作台（默认 http://127.0.0.1:8000）
.\.venv\Scripts\xhs-insight.exe serve
```

打开浏览器访问 <http://127.0.0.1:8000>。

首次体验建议保持勾选**演示模式**：使用本地合成样例数据与规则分析器，无需任何 API Key 即可完成“新建研究 → 采集进度 → 方案确认 → 报告查看 → 导出”的完整流程。

### 使用真实模式

```powershell
Copy-Item config\config.example.yaml config\config.yaml
Copy-Item .env.example .env
# 编辑 .env 填入模型与所需数据源密钥
```

在概览页取消勾选演示模式后，即可使用真实数据源与 LLM 生成报告。真实模式需要至少配置 `DEEPSEEK_API_KEY`；未配置时分析阶段会降级为统计型兜底报告，不会编造结论。

### 命令行快速体验

```powershell
# 演示模式：采集 + 规则分析 + 报告
.\.venv\Scripts\xhs-insight.exe run --keyword "宠物 出行" --demo

# 仅执行采集（完成后可在 Web 页面选择分析方案）
.\.venv\Scripts\xhs-insight.exe collect --keyword "人体工学椅" --max-notes 30 --max-total-comments 500

# 查看数据源健康状态
.\.venv\Scripts\xhs-insight.exe health
```

---

## 配置说明

### 环境变量（`.env`）

`.env` 已被 `.gitignore` 忽略，不会进入版本库；`.env.example` 仅提供空模板。

| 变量 | 是否必填 | 用途 |
|---|---|---|
| `DEEPSEEK_API_KEY` | 真实分析必填 | 主模型 API Key（默认 `deepseek-flash`，OpenAI 兼容接口） |
| `OPENANY_API_KEY` | 可选 | OpenAny 研究型 MCP 的 API Key，按次计费 |
| `MIMO_API_KEY` / `MIMO_BASE_URL` | 可选 | 备用模型 API Key 与服务地址，默认关闭 |
| `AUTHOR_HASH_SALT` | 可选 | 作者哈希盐；留空时首次运行自动生成到数据目录 |
| `XHS_ACCESS_TOKEN` | 可选 | 配置后页面/API 启用访问令牌保护；API 请求头使用 `Authorization: Bearer <token>` |
| `XHS_NOTIFY_WEBHOOK` | 可选 | 任务完成/失败时 POST JSON 通知的 Webhook 地址 |
| `XHS_HOME` / `XHS_BASE_DIR` | 可选 | 指定数据根目录（便携版默认使用可执行文件所在目录） |
| `XHS_WEIBO_COOKIE_FILE` | 可选 | 覆盖微博登录 Cookie 文件路径 |

### 配置文件（`config/config.yaml`）

仓库只提供 `config/config.example.yaml`，复制后按需修改：

- `app`：数据目录、报告目录、时区、监听地址与端口
- `security`：脱敏保留天数、日志保留天数、访问令牌环境变量名
- `sources`：各数据源启停、优先级、命令、工具白名单、登录方式与时间预算
- `resilience`：任务/数据源截止时间、重试、熔断阈值、限流与随机延迟
- `quality_gate` / `platform_quality_gates`：全局与平台级样本质量门槛
- `storage`：SQLite 路径与缓存有效期
- `llm`：主/备用模型、超时、重试、token 预算与单价配置
- `analysis_plan`：自动分块三档方案与安全上限
- `web_supplement`：可选的第三方网页搜索/抓取补充（默认关闭）

以下字段可在 Web 页面“数据与备份”中直接修改并即时生效，保存到本机数据库或 `.env`：

- 模型 API Key（页面不回显明文）
- 模型与预算配置（模型名、超时、重试、分块参数、默认分析档位）
- 费用估算（DeepSeek 官方价目 / 自定义统一单价 / 自定义阶梯价）
- 数据源启停与优先级、限流/熔断参数
- 网页搜索与抓取补充配置

> 页面中修改的模型/预算参数与数据源设置保存在本机 SQLite；`.env` 与 `config.yaml` 中与密钥、登录态相关的文件不会提交到 Git。

---

## 数据源说明

| 数据源 ID | 平台 | 接入方式 | 登录 / 费用 | 说明 |
|---|---|---|---|---|
| `xpzouying_xhs` | 小红书 | 本机 MCP（HTTP，可托管进程） | 本机扫码登录；免费 | 默认启用的开源方案；多排序/筛选多路搜索并按笔记去重 |
| `openany_xhs` | 小红书 | OpenAny 研究型 MCP | `OPENANY_API_KEY`；按次计费 | 默认关闭，适合作为付费备选；评论可通过网关接口补充 |
| `bilibili_free` | B站 | 本地 MCP（stdio） | 本机扫码登录；免费 | 需要本地准备 `tools/bilibili-mcp/mcp_server.py` 及依赖；可选抓取视频字幕 |
| `weibo_free` | 微博 | 本地只读 MCP 包装器（stdio） | 本机扫码登录；免费 | 访客模式下单页结果较少，登录后可尝试翻页；依赖 `mcp-server-weibo` |
| `zhihu_free` | 知乎 | 本地只读浏览器 worker | 系统 Edge/Chrome 持久化 Profile 登录；免费 | 默认关闭；可在健康页启用并扫码登录 |
| `douyin_free` | 抖音 | 本地只读浏览器 worker | 系统 Edge/Chrome 持久化 Profile 登录；免费 | 默认关闭；平台风控与页面结构变化较快，自动采集不保证稳定，支持手动导入兜底 |
| `manual_import` | 手动兜底 | CSV / JSON / TXT 或粘贴文本 | 无 | 所有平台不可用或需要补充时使用 |
| `demo_xhs` | 演示 | 本地合成 fixture | 无 | 仅演示模式启用 |

**本地 MCP / 浏览器工具说明**

- `tools/xiaohongshu-mcp/`、`tools/bilibili-mcp/` 等第三方可执行文件与依赖体积较大、可能涉及单独的许可，**不包含在本仓库**，需要按 `config.example.yaml` 的注释在本机准备。
- 应用会自动托管配置了 `managed_process` 的本机 MCP 进程，退出时只停止自己拉起的进程，并使用 Windows Job Object 避免留下孤儿进程。
- 浏览器源使用系统安装的 Edge/Chrome（不下载 Chromium），登录态保存在本机 `data/browser_profiles/`，不会进入打包压缩包。
- 所有平台适配器只允许只读工具（搜索、详情、评论、状态查询）；写操作工具会在配置校验阶段被拒绝。

---

## 分析模板

每个模板都包含独立的输入参数 Schema、样本门槛、证据要求与报告渲染方式；完整列表见[内置分析模板](#3-11-个内置分析模板)。

模板的通用机制：

- **复用已有语料**：概览页选择“复用已有任务”，或在任务详情/报告页点击“用其他模板分析”，即可基于同一份已采集笔记与评论生成新的子任务，不再请求平台。
- **模板参数**：如品牌、对比对象、预算区间、场景、关注维度等，会在新建研究或复用分析时动态展示并校验。
- **证据门槛**：不同模板要求每条结论至少若干条独立证据；证据不足会降级为部分结果或提示，不会补造结论。
- **结果反馈**：模板发现条目支持“有用 / 无用”反馈，便于评估模板质量。

---

## 自动分块、费用预估与计价

### 三档分析方案

普通用户只需在报告生成前选择档位，系统会自动推导分块与预算：

| 档位 | 单块 token 目标 | 最大分块数 | 特点 |
|---|---|---|---|
| `fast` 快速 | 40000 | 200 | 分块更大、调用更少、费用更低 |
| `balanced` 均衡（默认） | 20000 | 200 | 兼顾召回、上下文聚焦与费用 |
| `quality` 质量 | 12000 | 300 | 分块更小、调用更多、上下文更聚焦 |

- 三档都会尽可能纳入全部有效语料；区别在于分块大小、调用次数和上下文聚焦程度。
- 生成报告前会展示计划分块数、预计调用次数、预计覆盖比例与费用预估；确认后才真正调用模型。
- 默认开启“采集后先确认分析方案与费用预估”，也可在高级设置中切回采集后按默认档位自动分析。

### 预算与安全上限

- 输出预算会按单块实际输出估算，并预留约 1.5 倍余量及基础开销，避免最后一块 JSON 被截断。
- `analysis_plan.safety` 提供单任务安全上限：默认单任务费用约 20 元、调用 500 次、输入 2,000,000 token、输出 1,000,000 token。
- 页面“高级设置”仍保留手动分块与 token 预算兜底（默认关闭），仅供需要人工控制的场景使用。
- 模型输出 JSON 不合法或字段校验失败时，会按 `max_repairs` 尝试修复；修复失败则触发降级，而不是直接伪造数据。

### 费用计价方式

LLM 费用估算支持三种配置方式：

1. **DeepSeek 官方价目**（`pricing.source: deepseek_official`）：内置 `deepseek-flash`、`deepseek-v4-pro` 的缓存命中/未命中与高峰/空闲价格，按北京时间计算时段。
   - 高峰时段：周一至周五（不含配置的中国法定节假日）09:00–12:00、14:00–18:00。
   - 空闲时段：其余时间（含周末与节假日），价格约为高峰的一半。
   - 方案确认时同时展示当前时段预计、空闲时段预估与全未命中上限。
2. **自定义统一单价**（`pricing.source: custom`）：配置输入/输出每百万 token 单价，兼容旧配置。
3. **自定义分模型阶梯价**：在 `pricing.models.<model>` 下为模型配置缓存命中/未命中与高峰/空闲价格。

每次 LLM 调用会记录模型、token、缓存命中/未命中、计价时段、计价快照与费用估算；报告中的“分析费用估算”会对比预计与实际，数据页“用量统计”可查看累计费用和缓存命中情况。估算仅用于本地参考，最终扣费以模型服务商账单为准。

### 网页搜索与抓取补充（可选，默认关闭）

- 通过 DeepSeek Search / Fetch 为所有分析模板提供第三方网页参考（价格、评价、规格、政策等）。
- 结果只写入报告的“第三方网页补充”区块，不写入平台语料、平台统计或证据门槛。
- 按成功请求计费（默认每 1000 次 5 元），支持日预算、单任务查询/抓取上限与缓存；达到上限自动跳过，不影响原报告产出。

---

## 报告中心与历史版本

- **页面入口**：`/reports` 报告中心；每个任务报告页 `/reports/{task_id}`。
- **报告内容**：封面摘要、样本口径与质量分项、分析方案与费用对账、平台分解、跨平台共识、核心发现、原文证据、第三方补充、局限性与声明。
- **历史版本**：同一任务再次分析或重新生成报告时，旧版本会写入 `report_history` 表，不再被覆盖。
  - 报告页工具栏出现“历史版本（N）”菜单，可切换查看旧版本；
  - 旧版本页面会显示提示与“返回最新报告”，下载、打包、只读分享都会带上对应 `report_id`；
  - 任务详情会显示“报告版本 N 个 · 切换历史版本”。
- **导出格式**：Markdown、JSON、CSV、HTML、ZIP 打包；支持打印/存为 PDF。
- **只读分享页**：`/reports/{task_id}/share`，不展示操作按钮，并带 `X-Robots-Tag: noindex`。
- **报告导出命名**：备份、报告包、反馈导出文件名使用 `insightdeck-*` 前缀。

---

## 订阅监控、对比与效果评估

### 订阅监控

- 在“订阅监控”页创建规则：关键词、运行间隔（最小 5 分钟、最大 43200 分钟）、笔记/评论上限、平台与配额、分析模板与参数。
- 调度器随 Web 服务运行，同一时刻只执行一个任务；每次触发会生成新的任务并保留历史报告版本。
- 配置 `XHS_NOTIFY_WEBHOOK` 后，任务完成或失败会 POST JSON 通知（含关键词、状态、报告链接等）；未配置时不会发起外部请求。

### 报告对比与趋势

- **报告对比**：同一关键词或不同任务之间对比模板、样本、质量分与核心发现。
- **趋势监控**：按关键词查看多次研究的主题变化，辅助判断舆情或需求迁移。

### 效果评估与反馈

- **黄金集**：手动维护标准痛点条目，或从历史报告一键加入黄金集。
- **评估**：将报告与黄金集对比，查看召回/覆盖情况，判断分析质量是否稳定。
- **反馈**：对痛点排行与模板发现标记“有用 / 无用”，可在用量统计页导出反馈 CSV。

---

## CLI 命令

安装后会注册 `xhs-insight` 命令（Windows 虚拟环境路径为 `.\.venv\Scripts\xhs-insight.exe`）。

| 命令 | 说明 | 常用参数 |
|---|---|---|
| `serve` | 启动本地 Web 工作台 | `--host`、`--port`、`--open-browser`、`--config` |
| `run` | 采集、分析并生成报告 | `--keyword`、`--max-notes`、`--max-comments-per-note`、`--max-total-comments`、`--refresh`、`--demo`、`--source` |
| `collect` | 只执行采集与降级链 | 同 `run` 的采集参数 |
| `analyze` | 对已采集任务执行抽取、聚类与打分 | `--task-id`、`--force` |
| `report` | 基于已有分析结果生成/重新生成报告 | `--task-id` |
| `health` | 查看数据源健康状态或重置熔断/限流 | `--reset <source_id>`、`--reset-rate-limit <source_id>` |
| `import` | 手动导入兜底数据 | `--task-id`、`--file`、`--format auto/csv/json/text`、`--paste` |
| `purge` | 清理过期匿名数据、缓存与日志 | `--older-than-days`、`--dry-run` |
| `backup` | 生成 SQLite 一致性备份 | `--output` |
| `restore` | 校验并恢复数据库备份（自动保存回滚快照） | `--file`、`--yes` |

示例：

```powershell
# 启动服务并自动打开浏览器
.\.venv\Scripts\xhs-insight.exe serve --open-browser

# 演示模式跑完整流程
.\.venv\Scripts\xhs-insight.exe run --keyword "宠物 出行" --demo

# 只采集，之后在 Web 页面确认分析方案
.\.venv\Scripts\xhs-insight.exe collect --keyword "人体工学椅" --max-notes 30 --max-total-comments 500

# 查看健康状态 / 重置某数据源熔断
.\.venv\Scripts\xhs-insight.exe health
.\.venv\Scripts\xhs-insight.exe health --reset xpzouying_xhs

# 备份与恢复
.\.venv\Scripts\xhs-insight.exe backup --output .\backup.db
.\.venv\Scripts\xhs-insight.exe restore --file .\backup.db
```

---

## HTTP API 概览

Web 页面与前端交互均通过本地 JSON API 完成；启用访问令牌后，API 请求需携带 `Authorization: Bearer <token>`。

| 方法 | 路径 | 说明 |
|---|---|---|
| `GET` | `/healthz` | 健康检查 |
| `POST` | `/api/tasks` | 新建采集/分析任务（支持 `demo`、`platforms`、`platform_quotas`、`template_id`、`reuse_task_id` 等） |
| `GET` | `/api/tasks` / `/api/tasks/{task_id}` | 任务列表 / 任务详情 |
| `POST` | `/api/tasks/{task_id}/analysis-plan` | 计算自动分块与费用预估方案 |
| `POST` | `/api/tasks/{task_id}/analyze` | 按确认的方案开始分析 |
| `POST` | `/api/tasks/{task_id}/report` | 重新生成报告 |
| `POST` | `/api/tasks/{task_id}/analyses` | 基于已有语料创建模板分析子任务 |
| `GET` | `/api/templates` | 模板清单与参数 Schema |
| `GET` | `/api/platforms` | 平台与可用数据源 |
| `POST` | `/api/tasks/{task_id}/finding-feedback` | 模板发现反馈 |
| `POST` | `/api/tasks/{task_id}/feedback` | 痛点反馈 |
| `GET/POST/PUT/DELETE` | `/api/watch-rules*` | 订阅规则管理、运行与启停 |
| `GET` | `/api/reports/compare` / `/api/trends` | 报告对比 / 趋势 |
| `GET/POST` | `/api/golden-set*` | 黄金集维护 |
| `GET/POST` | `/api/health*`、`/api/sources/*` | 数据源健康、启停、登录与进程管理 |
| `POST` | `/api/settings/llm`、`/api/settings/llm-keys`、`/api/settings/resilience`、`/api/settings/web-supplement` | 运行参数与密钥配置 |

页面路由包括：`/`（概览）、`/tasks`、`/reports`、`/keywords`、`/trends`、`/compare`、`/watch`、`/eval`、`/usage`、`/data`、`/health`、`/import`。

> 完整路由与字段以 `src/xhs_insight/web/app.py` 为准。

---

## 目录结构

```text
InsightDeck/
├── src/xhs_insight/
│   ├── adapters/               # 平台适配器、MCP 客户端、浏览器 worker、演示数据
│   ├── analysis_templates/     # 11 个分析模板定义与参数校验
│   ├── enrichment/             # 网页搜索/抓取补充与缓存
│   ├── llm/                    # OpenAI 兼容客户端、Prompt、JSON 修复
│   ├── observability/          # JSONL 事件日志、通知
│   ├── pipeline/               # 归一化、脱敏、质量门槛、分块规划、报告渲染
│   ├── resilience/             # 重试、熔断、限流、预算与时钟
│   ├── storage/                # SQLite 访问、Repository、备份恢复
│   │   └── migrations/         # 0001–0017 SQL 迁移
│   ├── web/                    # FastAPI 应用、Jinja2 模板、静态资源
│   ├── cli.py                  # CLI 命令入口
│   ├── config.py               # 配置加载与校验
│   ├── models.py               # Pydantic 模型
│   └── orchestrator.py         # 任务状态机与主流程编排
├── tests/                      # 单元、集成与页面测试
├── config/config.example.yaml  # 配置示例（实际 config.yaml 不提交）
├── .env.example                # 环境变量模板（实际 .env 不提交）
├── packaging/                  # PyInstaller 便携版构建脚本与 spec
├── scripts/poc/                # 真实环境 POC 验证脚本
├── pyproject.toml
└── README.md
```

本地运行后会生成但不进入 Git 的目录与文件包括：`data/`（SQLite、日志、缓存、浏览器 Profile）、`reports/`、`dist/`、`build/`、`tools/`、`.env`、`cookies.json`、`config/config.yaml` 等。

---

## 数据与隐私边界

- **本地优先**：除已配置的 LLM API、MCP 数据源与可选的网页搜索补充外，不向外部发送数据；不提供云同步与多用户服务。
- **采集只读**：不发布、不评论、不点赞、不关注、不私信；不绕过登录、验证码、付费墙；默认关闭写操作工具。
- **入库脱敏**：手机号、微信号、邮箱、身份证号、链接与 `@` 提及在入库前替换为占位符；作者标识使用加盐哈希；令牌类参数不写入日志与报告。
- **数据保留**：匿名数据、报告与日志默认保留 7 天，可通过 `purge` 或启动时自动清理；备份与恢复不会修改原始平台数据。
- **访问控制**：默认仅监听 `127.0.0.1`；如确需局域网访问，请配置 `XHS_ACCESS_TOKEN` 并妥善保管。
- **仓库边界**：本仓库只包含源码、测试、配置示例与构建脚本；以下私有/运行时内容已通过 `.gitignore` 排除，不随仓库分发：
  - 密钥与登录态：`.env`、`cookies.json`、`bili_credential.json`、`config/config.yaml`、`tools/` 下的凭证与本地工具
  - 数据与产物：`data/`、`reports/`、`dist/`、`build/`、`*.db`、`*.sqlite3`、日志
  - 个人内容与内部资料：个人图文素材、报告截图、内部方案文档等
- **AI 声明**：报告固定包含“由 AI 辅助分析，仅基于本次样本”的声明；结论不代表全平台，也不构成法律、医疗或投资建议。

---

## 测试与质量

```powershell
# 安装开发依赖
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"

# 全量测试（默认跳过真实环境 POC 用例）
.\.venv\Scripts\python.exe -m pytest -q
```

- 自动化测试覆盖：配置加载、数据库迁移、采集降级、限流熔断、脱敏、质量门槛、自动分块、费用预估与计价、模板抽取与证据校验、报告导出、历史版本、页面路由、订阅规则、备份恢复等。
- 真实环境测试默认跳过，需显式设置环境变量：
  - `XHS_LIVE_BROWSER_TESTS=1`：运行 `tests/test_live_browser.py`（需要本机已登录知乎/抖音并有系统 Edge/Chrome）
  - `XHS_RUN_LIVE_TEMPLATE_POC=1`：运行 `tests/test_live_templates.py`（需要本地服务与已登录数据源）
- 真实 POC 脚本位于 `scripts/poc/`，记录会写入本地 `data/poc_records/`（不进入 Git）。

---

## Windows 便携版构建

```powershell
powershell -ExecutionPolicy Bypass -File packaging\build.ps1
```

构建产物：

- `dist/xhs-insight/xhs-insight.exe`：便携版主程序；双击启动 Web 并自动打开浏览器，数据默认保存在可执行文件同级目录。
- `dist/xhs-insight-windows-x64.zip`：干净便携压缩包（不包含 `.env`、Cookie、登录态、数据库、报告与浏览器 Profile）。

说明：

- 构建脚本会保留原便携目录中的运行数据（`data`、`reports`、`.env`、`cookies.json`、Node 工具凭证、`config\config.yaml` 等），并在生成干净 zip 后恢复，避免重建丢失本地数据。
- 若未准备 `tools/xiaohongshu-mcp` 或 `tools/bilibili-mcp`，构建仍会继续，但对应本机 MCP 源不可用；可在 `config.yaml` 中调整或改用手动导入。
- 修改 `src/xhs_insight/web` 下的模板或静态资源后需要重新构建，便携版才会包含最新页面。

---

## 已知限制

- 数据源依赖平台页面结构与登录态，平台风控、验证码、接口变更都可能导致采集中断；工具会降级并记录原因，但无法保证长期稳定。
- 抖音自动采集受平台验证与页面变化影响较大，默认关闭且不保证自动采集成功；建议人工导入兜底。
- 免费源的单页/翻页能力有限，各平台样本量与用户结构不同，频次、机会分只适合在样本内比较，不应直接等同于全平台结论。
- LLM 分析存在不确定性：证据不足、JSON 修复失败或预算上限触发时会降级或输出部分结果；报告会标注降级与局限，但使用前仍应核对原文。
- 费用估算基于配置的价目与预计 token，最终扣费以模型服务商账单为准。
- 本项目未针对高并发或多用户做设计，不建议直接暴露到公网。

---

## 常见问题

**端口被占用？**

```powershell
.\.venv\Scripts\xhs-insight.exe serve --port 8001
```

**提示当前已有任务运行中？**

任务按设计全局串行执行（并发为 1），等待当前任务完成即可。

**数据源登录失效或触发熔断？**

在“数据源健康”页重新扫码登录，并点击“重置熔断”；或执行：

```powershell
.\.venv\Scripts\xhs-insight.exe health --reset xpzouying_xhs
```

**调整采集数量时提示超出范围？**

页面已标注每项的最小–最大范围：笔记上限 `1–100`、单篇评论上限 `0–100`、总评论上限 `0–2000`；超出范围会在提交前给出中文提示，平台配额也适用同样范围。

**报告被重新生成后旧版本不见了？**

不会。新版本会写入 `report_history`，报告页“历史版本”菜单可切换旧版本；旧报告文件同名覆盖的问题已通过历史表与 `report_id` 路由解决。

**数据存储在哪里？**

默认位于 `data/xhs_insight.db`、`data/logs/*.jsonl`、`reports/`；已在 `.gitignore` 中忽略。可通过 `XHS_HOME` 指定其他数据根目录。

**想清理旧数据？**

```powershell
.\.venv\Scripts\xhs-insight.exe purge --older-than-days 7 --dry-run
.\.venv\Scripts\xhs-insight.exe purge --older-than-days 7
```

---

## 免责声明

本项目仅用于本机个人研究与学习，默认以只读、低频方式访问公开内容；请遵守所访问平台的服务条款、robots 规则与当地法律法规，合理设置请求频率与数据保留时间，不得用于大规模爬取、商业转售、骚扰或任何侵权用途。报告由程序与 AI 辅助生成，仅代表本次采集样本，不构成对任何品牌、产品或个人的法律评价、质量鉴定或购买建议。

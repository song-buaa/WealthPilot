# WealthPilot

WealthPilot 是 AI 驱动的个人全生命周期财富管理平台（Personal Wealth Management Platform），以 ChatGPT + MCP + Web 为产品入口及交互体系。

## 4.x 产品蓝图

| 领域 | 正式业务模块 | 核心能力 |
| --- | --- | --- |
| 基础设施 | 4.0 MCP 架构 | 公共协议、工具发现、权限及运行架构 |
| 基础设施 | 4.1 Data Center | 统一接入、资产账本、行情、财务及数据质量 |
| 投资管理 | 4.2 单标决策 | 单一资产研究、价值判断与执行建议 |
| 投资管理 | 4.3 资产配置 | 战略目标、投资理念、正式 Policy 与风险纪律 |
| 投资管理 | 4.4 量化策略 | 策略研究、S3 企业质量与估值、专业方法及研究验收 |
| 投资管理 | 4.5 组合评估 | 实际投资组合的配置、风险、调整模拟、决策记录及复盘 |
| 投资管理 | 4.6 IPO 申购 | IPO 机会、上市前研究、发行估值及申购决策 |
| 投资管理 | 4.7 收益分析 | 实际期间投资收益、账户/类别/标的绩效、资金流及收益归因（规划建设） |
| 个人财务管理 | 4.8 消费分析 | 账单处理、消费分类统计及支出管理 |
| 个人财务管理 | 4.9 养老规划 | 养老资产权益、退休收入及资金缺口规划 |
| 个人财务管理 | 4.10 住房规划 | 住房公积金、住房专项资金、未来购房、房产与住房贷款规划（按需建设） |
| 个人财务管理 | 4.11 综合财务管理 | 整体资产负债、收入现金流、偿债、财富增长及财务健康 |

模块编号表示长期业务归属。2026-12-05 PO 确认新增 4.7 收益分析，原消费、养老依次顺延至 4.8、4.9；同日新增 4.10 住房规划，综合财务管理最终顺延至 4.11。历史编号及技术标识保持。详细职责、数据权威与复用边界见[正式模块定义](docs/ARCHITECTURE_CURRENT.md#4x-正式产品模块)。现有 Web「财富总览」归入 4.11 综合财务管理，页面名称留待统一 Web UI 设计调整。阶段性进展见[版本历史](#版本历史)、[4.1 结项记录](docs/releases/v4.1.md)及[4.2 实施记录](docs/V42_IMPLEMENTATION.md)。

## 使用入口

- **ChatGPT + MCP**：查看已登记的财富、持仓、行情及政策，按需调用单标决策、组合评估、公司池研究与消费分析。单标长研究通过 `start_position_analysis` 启动，用同一 `job_id` 在 `get_position_analysis_result` 取回。注册条件、权限及读写边界见 [MCP 工具清单](docs/CAPABILITY_REGISTRY.md#mcp-工具清单)。
- **Web**：按原入口管理资产负债、投资账户、消费及投资行动。交易继续经原风控、确认版本及 Web 人工最终确认。
- **开发**：MacBook 开发、Mac mini 生产。使用 [AGENTS](AGENTS.md)、[当前架构](docs/ARCHITECTURE_CURRENT.md)、[工程治理](docs/PROJECT_GOVERNANCE.md)、[能力索引](docs/CAPABILITY_REGISTRY.md)及[隔离开发](docs/dev_setup.md)。

## 运行模式

WealthPilot 维护两种明确隔离的本地运行模式：

- **Public Demo**：使用临时 SQLite 数据库和固定 Seed；`PUBLIC_DEMO_MODE=true`、`BROKER_MODE=mock`，默认禁止真实行情、LLM 与券商连接，且交易入口由总闸门拦截。
- **Self-use / Private Full Mode**：使用用户本地数据库与 ignored 环境配置，可按需启用真实 LLM、行情和券商只读能力；任何真实交易能力都必须单独、显式放行。

两种模式不得共用数据库或凭证配置。IBKR 的稳定验收基线保持 Gateway Read-Only API、`IBKR_READ_ONLY_MODE=true` 与 `ENABLE_IBKR_LIVE_TRADING=false` 三重护栏；读取账户、持仓和已有订单不等于授权下单。

## 技术栈

### 前端

- **React 19** + **Vite 8** + **TypeScript**
- **Tailwind CSS v4**
- **React Router v7**（客户端路由）
- **Zustand v5**（状态管理）
- **Recharts**（资产分布图表）
- **ReactMarkdown** + remark-gfm（AI 对话渲染）
- **Lucide React**（图标）

### 后端

- **Python 3.11**
- **FastAPI** + **uvicorn**（RESTful API + SSE 流式接口）
- **SQLAlchemy 2.0**（ORM，SQLite）
- **Pydantic v2**（数据契约与字段校验）
- **OpenAI 2.29.0**（LLM 调用）
- **LangGraph**（保留图/工具层依赖；当前决策主路径为 PEER service）
- **LangChain**（Text Splitter 文档切片）
- **AKShare**（港股 / A 股行情数据）
- **Alpha Vantage API**（美股基本面 / 新闻 / 财报数据）
- **Tiger OpenAPI SDK / Futu OpenD / 盈透 API / 国金 QMT API**（券商持仓同步）
- **ib_async**（IBKR 受合约身份、路由和人工授权护栏约束；包含已验证的 LSE USD 上市身份 / SMART 执行路径）

## 架构概览

```mermaid
flowchart LR
    Chat["ChatGPT"] --> MCP["4.0 MCP 架构"]
    Web["Web"] --> Core["现有业务服务 / PEER"]
    MCP --> Core
    Core --> Invest["投资管理 4.2–4.7"]
    Core --> Finance["个人财务管理 4.8–4.11"]
    Invest --> Data["4.1 Data Center"]
    Finance --> Data
    Invest -. 合格分析结果 .-> Finance
```

详细运行拓扑见[当前架构](docs/ARCHITECTURE_CURRENT.md)。

## 目录结构

```
WealthPilot/
├── frontend/                        # React SPA
│   ├── src/
│   │   ├── pages/
│   │   │   ├── Dashboard.tsx        # 投资账户总览
│   │   │   ├── WealthOverview.tsx   # 财富核心净资产口径
│   │   │   ├── Consumption.tsx      # 消费账单与经济事件分析
│   │   │   ├── Discipline.tsx       # 投资纪律
│   │   │   ├── Research.tsx         # 投研观点
│   │   │   ├── Decision.tsx         # 投资决策（SSE + ExplainPanel）
│   │   │   ├── Action.tsx           # 投资行动（行动清单 + 行动记录）
│   │   │   └── UserProfile.tsx      # 用户画像
│   │   ├── components/
│   │   │   └── layout/              # AppLayout, Sidebar
│   │   ├── lib/
│   │   │   ├── api.ts               # 所有 API 调用封装（含 SSE streamDecisionChat）
│   │   │   └── fmt.ts               # 数字/货币格式化工具
│   │   └── store/
│   │       └── decisionStore.ts     # 决策页面状态管理
│   ├── package.json
│   └── vite.config.ts               # Vite proxy → :8000
│
├── backend/                         # FastAPI 服务层
│   ├── main.py                      # 完整业务入口，路由及原 lifespan
│   ├── api/
│   │   ├── portfolio.py             # 持仓/负债/告警/导入接口
│   │   ├── discipline.py            # 纪律规则/手册/评估接口
│   │   ├── research.py              # 观点/文档/卡片接口
│   │   └── decision.py              # SSE 对话/Explain/会话接口
│   ├── agents/                      # PEER Multi-Agent（v3.0 新增）
│   │   ├── planning_agent.py        # 意图识别 + LLM Skill Selector
│   │   ├── executing_agent.py       # 数据执行层
│   │   ├── expressing_agent.py      # LLM 推理 + SSE 流式输出
│   │   ├── reviewing_agent.py       # 双层质量校验
│   │   ├── contracts.py             # Agent 间数据契约（结构化任务与结果）
│   │   └── adapters.py              # v2/v3 适配层
│   ├── services/
│   │   ├── decision_service.py      # 唯一 PEER 决策入口；无 v2/v3 切换 flag
│   │   ├── decision_service_v3.py   # v3 Multi-Agent 编排
│   │   └── broker_sync/             # 券商持仓同步子系统（v3.0 新增）
│   │       ├── tiger_adapter.py     # 老虎证券适配器
│   │       ├── futu_adapter.py      # 富途证券适配器
│   │       └── sync_service.py      # cron 调度 + 时序写入
│   └── knowledge/                   # 知识索引/检索服务；源文件在根 knowledge_base/
│
├── decision_engine/                 # 投资决策引擎（v2/v3 共用）
│   ├── data_loader.py               # 持仓 + 投研数据加载（LLM 语义匹配）
│   ├── llm_engine.py                # LLM 决策生成（7 档结论 + confidence）
│   ├── rule_engine.py               # 规则前置检查
│   ├── signal_engine.py             # 4 维度信号生成
│   ├── pre_check.py                 # 决策前置校验
│   ├── decision_flow.py             # 决策流程编排
│   └── types.py
│
├── intent_engine/                   # 意图识别引擎
├── app/                             # 核心业务逻辑
│   ├── models.py                    # SQLAlchemy ORM 模型
│   ├── database.py                  # 数据库基础设施
│   ├── analyzer.py                  # 持仓分析引擎
│   └── discipline/                  # 纪律子模块
│
├── skills/                          # 13 个内部 Skill（原子、组合与旁路）
│
├── knowledge_base/                  # 私有知识库（Markdown 真相源）
│
├── pocs/                            # 含当前生产 MCP / worker 与原生部署工具，保留历史目录名
├── docs/                            # 当前治理/架构/执行说明和历史验收文档
│   └── architecture-v3.svg          # v3.0 系统架构图
├── tests/                           # 单元测试（含 18 回归用例）
├── requirements.txt
└── .env.example
```

## MacBook 本地开发快速开始

### 1. 安装依赖

```bash
# Python 依赖
pip install -r requirements.txt

# 前端依赖
cd frontend && npm install
```

### 2. 配置 API Key

```bash
cp .env.example .env
# 编辑 .env，填入：
#   WEALTHPILOT_OPENAI_API_KEY        — 集中模型配置（Sol/Luna；显式旧版回滚）
#   TIGER_ID              — 老虎证券持仓同步（可选）
#   TIGER_PRIVATE_KEY_PATH — 老虎证券私钥路径（可选）
#   FUTU_HOST / FUTU_PORT — 富途 OpenD 连接配置（可选）
#   SNOWBALL_ACCOUNT      — 盈透证券持仓同步（可选）
#   IBKR_ACCOUNT / IBKR_PORT — 盈透 IBKR 下单配置（可选）
#   BROKER_MODE           — 下单券商切换（mock / tiger / ibkr）
source .env
```

隔离 Demo 使用 `PUBLIC_DEMO_MODE=true`、`DEMO_ALLOW_MARKET_DATA=false` 和
`BROKER_MODE=mock`，并通过 `WEALTHPILOT_DB_PATH` 指向临时数据库。Demo 必须设置
`DEMO_ACCESS_PASSWORD`；无需输出校验 Skill 时，可将 `WP_USE_SKILL_OUTPUT_VALIDATOR` 设为 `false`。

v3.14 的 Execution Plan 在隔离 Demo 中使用提交的静态 OHLCV fixture 计算技术因子；
它不会连接实时行情、LLM、券商或交易接口。

### 3. 启动开发应用

```bash
# 终端 1：启动后端
uvicorn backend.main:app --reload --port 8000 --host 127.0.0.1

# 终端 2：启动前端
cd frontend && npm run dev
```

浏览器访问 **http://localhost:5173**。以上为 Dev 命令，不用于替换现有 Mini 启动配置。完整 `backend.main` 的非 Demo lifespan 包含原同步/调度、孤儿扫描、OrderPoller 与触发评估；启动前核对本地数据库、券商模式和授权。生产使用已验收的原 launchd 入口、固定 SHA 与独立运行配置；不复制整份 Dev `.env`。

Mini 已运行完整 Web/Core 与独立 MCP/Tunnel。生产维护沿用现有四个 launchd label、各组件固定 SHA 和代码外配置；不以 Dev 命令覆盖生产包装器，也不为文档收口启停任务或重新迁移数据。

### 4. 运行测试

```bash
python scripts/check_engineering_docs.py
git diff --check
```

代码改动按实际影响运行必要的定向测试。命令、隔离环境和全量回归例外见[开发说明](docs/dev_setup.md)及[治理文档第 6 节](docs/PROJECT_GOVERNANCE.md#6-质量门与当前基线)。

## 版本历史

- **v4.1 RELEASED**（2026-10-22）：交易安全、统一资产数据与固定视图、成交同步、数据质量、条件历史归因、交易体验及国金双次自动同步；[正式结项与观察边界](docs/releases/v4.1.md)。

- **v4.0 功能范围收口**（2026-10-16）：五大 ChatGPT 场景、七只读 MCP 工具、完整原 Core/Web 与 Mini 生产部署；Tag 尚未创建。

详见 [CHANGELOG.md](CHANGELOG.md)。

**近期主要版本：**

- **v3.15.1**（2026-08-18）：建立 canonical asset classification，分离 Broker security type、vehicle type 与 economic asset class，修复债券 ETF 被误归为权益的问题
- **v3.15.0**（2026-08-18）：Typed Trade Intent、多标的 ExecutionBatch、LSE USD Acc 合约身份校验、IBKR SMART 路由、WhatIf 与人工确认实盘执行闭环
- **v3.14.0**（2026-08-13）：K 线 Provider 解耦与降级链路、隔离 Demo 固定 Seed、Execution Plan 持久化、Self-use Full Mode 复原，以及 IBKR dedicated-loop 只读读取链路验收
- **v3.12**（2026-06-10）：投研观点模块收敛 — 长期价值判断入库沉淀 · 短期信号决策时取用即弃不再写库 · 前端收敛为两 tab
- **v3.11**（2026-06-10）：执行计划引擎 — 决策 → 规则引擎分批计划 → 盘中触发评估 → 人工确认下单 · Step C 对话调整 · Step E 观望主动发起 · 公开演示模式（PUBLIC_DEMO_MODE）
- **v3.10**（2026-06-10）：盈透证券 IBKR 接入 — 美股+港股 LIMIT 单 · 四闸门风控 · permId 收口 · paper/live 真连验证封板
- **v3.9**（2026-06-05）：国金证券 QMT A 股网关 — 主动拉取（pull-mode）同步持仓 · 22:00 定时任务 · 前端接通
- **v3.8**（2026-06-04）：Skills 生产接通 — C0/C1/C2 三个 Skill 双轨+flag 默认开启 · Skill 对账层（reconcile + manifest + phase map）
- **v3.7**（2026-05-19）：知识层清理与契约可观测性 — 删死代码 Skill · 修 _SKILL_BUNDLES_BY_ROUTE 漂移 · 显性化日志
- **v3.6**（2026-05-13）：私有知识库与 RAG 语义检索 — knowledge_base/ Markdown 知识仓库（投研观点 / 投资纪律 / 投资理念 / 配置原则）· Chroma 向量库 + OpenAI Embedding · wp-retrieve-principles Skill · 时效衰减打分 · File-as-Source-of-Truth 架构 · 引用来源标注
- **v3.5**（2026-05-12）：多会话管理与长对话记忆压缩 — ChatGPT 式多会话切换 · 消息持久化 · 短期窗口+中期摘要两层架构 · 投资场景定制摘要 · 全局时区修复
- **v3.4**（2026-05-12）：真实券商下单 — Tiger 老虎证券 LIMIT 单（美股+港股）· Symbol 标准化 · 美股新建仓评估 · paper / market 安全闸门 · 实盘验证通过
- **v3.3**（2026-05-12）：模块层架构收敛 — 资产配置融合到投资决策入口 · 组合级意图路由守门 · 自有资产配置理念注入
- **v3.2**（2026-05-11）：投资行动模块完整实现 — wp-action-planner Skill · BrokerAdapter 协议 · 风控引擎 · 全流程审计 · v2.6 SSE 代码清理 · PEER Agents 成为唯一决策路径
- **v3.1**（2026-05-09）：投资决策 AI 能力升级 — 富途实时行情 · AV 财报/分析师 · 老虎 K 线技术指标 · 资金流向五档信号 · 六段式深度分析框架 · 场景化模板 · 压力测试预计算 · 追问守门双保险
- **v3.0**（2026-05-05）：Multi-Agent 架构 — PEER 四 Agent · 12 个 Skills 协议 · LLM Skill Selector · 宏观分析增强 · 多标横向对比 · 券商持仓直连同步
- **v2.5**（2026-04-28）：投研观点模块 v2 — 三层架构 · 多数据源 · A 股支持 · 跨市场合并优化
- **v2.4**（2026-04-10）：决策对话策略优化 Phase 2 — 多轮持久化 · 智能标的澄清 · 7 档结论
- **v2.3**（2026-04-06）：资产配置模块 V1 — 五大类配置管理 · AI 对话 · 纪律校验
- **v2.0–v2.2**（2026-04-04 起）：全栈重写为 React+FastAPI，四核心模块完整落地，逐步完成用户画像重构与决策 I/O Contract 改造

## License

本项目基于 Apache License 2.0 开源，详见 [LICENSE](LICENSE) 文件。

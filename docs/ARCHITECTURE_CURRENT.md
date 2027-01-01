# WealthPilot 当前系统架构

**候选合同 · 4.4** [量化运营受限增量](v4.4/QUANT_CHAT_R01.md) 由私有 MCP 原进程转业务 Worker，读原策略账、原 4.3/4.5 与受控运营版本。确认仅追加运营限制，由原执行入口逐次读取，手工提醒使用原调度和私人通知。默认关闭，4.4 负责业务，4.0 协调发现，PM 管串行发布。本文不作为线上启用证据。


本文是 WealthPilot 产品模块、技术架构及数据权威的详细定义。任务入口见 [AGENTS](../AGENTS.md)，实现与验收索引见 [Registry](CAPABILITY_REGISTRY.md)，工程流程见[治理文档](PROJECT_GOVERNANCE.md)。

## 统一报告工作流 V2.0（#305）

V2 使用 [原 B-1 日界](../backend/services/portfolio_history/daily_state.py) 与原收益、财富观察来源。北京时间 00:00 为业务截止，00:10 保留底层冻结；00:30 原生 Chat 任务按真实证据准备草稿。周一至周六的截止产生日报，周日截止替换为七日周报，周期为上周日 00:00（含）至本周日 00:00（不含），使用周期内周一 ISO 年/周定位。市场收盘、实际观察、统计边界与生成时钟独立。年界和历史记录不改，月报尚未实施。

[共享确认合同](../backend/services/weekly_investment/report_workflow.py) 复用现有 Archive/PositionStore 的私有目录、权限校验、同根锁、容量检查、原子持久化与读回。V2 使用同一私有数据父根中的独立报告命名空间，防止把旧自动系统报告或历史计划/复盘原件写成新确认版本；没有第二套资产事实、账本、数据库或调度引擎。原系统自动捕获和报告持续作为来源证据。V2 草稿由应用层准备，冻结完整 Markdown、指标、图表、证据引用、模板版本和周期；预览形成 REVIEWING 版本与内容指纹，确认收据先持久化，再写入正式记录。CONFIRMED 未归档可按原确认幂等重试，正式读取只返回 ARCHIVED，修订追加新版本。原子写与实际用户确认均不等于交易、资金或政策授权。

R1 投资收益和 R2 财富总览按上述日/周边界，同一读者保留正式计算、条件估算及 UNKNOWN；资产变化不得解释为收益。 WP-305 Round 02：R1/R2 的 `view=input` 返回 `source_qualification`。仅 `QUALIFIED` 可进入正式候选，将 `required_evidence` 和 `required_metrics` 原样放入 `document.evidence` 与 `document.metrics`；完整指纹绑定组合、报告类型、截止与周期、权威来源摘要及覆盖质量。预览与首次确认都重新从原绑定读者核验，不接受缺失期末、未来期间或任意客户端引用。真实 PARTIAL 可呈现，权威结构化指标及 UNKNOWN 不允许改写；文案、解释、图表呈现及排版仍可讨论修改，应用层须核对与权威指标一致。源证据更新须重预览和确认，已合格持久确认后的归档失败可重试同一指纹；旧 ARCHIVED 原件保持。R3 周日复盘草稿可先缺同周期收益，但确认须引用实际最新正式收益周报和指纹。R4 计划由用户人工启动，目标下周，须读取上一完整周期同一正式收益与复盘；若收益修订致复盘引用已过期，重新复核后才允许计划。财富周报不阻塞 R4。原前四周窗口仍必须保留缺周；旧自动报告只能作为 V2 历史参考，不能冒充确认记录。

财富日报 V2 以 PO 2027-01-01 WP-295-DAILY-TEMPLATE Round 02 覆盖前轮八章及折叠约定。沿用原财富入口与卡片；固定七章、账户短名、同口径每日变化及七个自然日原冻结趋势，诊断仅在结构化证据中保留。实质性变更先经 PO 同意。见[固定日报标准](WP305_DAILY_HTML.md)及 tests/test_daily_report_html_v2.py。

部署默认保持原运行链，公共 V2 MCP 显式配置并绑定 Portfolio、读取与报告写入边界独立。切换旧自动正式报告语义与原生任务之前，必须实际验证同冻来源、候选、明确确认后正式归档、失败恢复、回退及旧历史读取。未确认不得阻断下一日冻结，不补造错过的日界。原生任务应绑定现有应用层目标 Chat，不能在产品研发 Chat 创建替代任务；首次自然准点、20分钟实际缓冲与视觉阅读由 PO 单独验收。生产状态以实地回执为准。

## 每日资产负债报告 V1.0（#295）

4.11 牵头的[正式批准](https://github.com/song-buaa/WealthPilot/issues/295#issuecomment-7860150999)采用 Asia/Shanghai 的 00:00 业务日界、原 B-1 00:10 同次冻结及 00:30 ChatGPT 只读推送。周末及节假日执行；实际捕获时间与业务截止、来源时间分别保留，不声称精确零点余额。

[原日状态作业](../backend/services/portfolio_history/daily_state.py)先提交投资日状态/年度绑定，再把同次只读冻结及同库养老投影分发给[日报归档](../backend/services/daily_wealth/service.py)。日报失败不回滚 B-1，原选择、hash、年界及收益资格不变；日报不创建普通 U1 候选或数据库表，避免污染 latest、请求限额或执行资格。原投资边界未选中本次观察时，日报只声称自己的实际冻结，年度绑定另存原 U1 引用。原窗口为 00:10（含）至 01:00（不含）；超窗无原冻结的日期为 MISSING。

同一次冻结包含 WealthService 核心总额、Portfolio 明细、手工资产负债及三支柱养老。确定性[八章模板](../backend/services/daily_wealth/render.py)不调用模型、行情、同步或 PEER。核心净资产、住房公积金子集、独立未计核心养老、扩展净资产及普通可投资资格分别呈现；目标、利率、原因无确认依据时 UNKNOWN，保留 #219/#227/#233 和 4.7 收益合同，不用持仓盈亏差分或 residual 归因。

私有 `config/daily-wealth-enabled.json`（0600）严格包含 `enabled`、`portfolio_id`、`first_business_date`、`root`、`quota_bytes`。root 只允许同一生产根 `data/daily-wealth`（0700，非符号链接），与原周报私有目录并列；复用原 Archive/PositionStore 的描述符路径校验、锁、fsync 和原子不可覆盖文件。冻结上限 4 MiB、Markdown 上限 1 MiB，配额显式 32 MiB 至 2 GiB，建议初始 512 MiB；无自动删除。单日大小与备份空间须现场实测，不承诺固定保留年限。

日报容量扫描对根及子目录中的精确名称 `.DS_Store` 允许同服务属主、单链接的普通文件，按实际字节计入配额，不打开内容。其他文件及目录原权限检查保持，拒绝同名目录、链接和特殊文件。容量失败日志仅记录阶段与稳定错误码。此修复不改变周报扫描或原归档合同；已过窗口且缺少合格完整冻结的日期仍为 MISSING。

按 `YYYY-MM-DD/v000001` 保存完整冻结 `capture.json`，再生成八章 `report.md`，最后用 `record.json` 作为原子正式发布标记；快照、正文及元数据均校验 SHA256 和 Portfolio/日键/修订。原件不覆盖；修订必须有原 Owner 批准引用、理由及同日原冻结 SHA，追加新版本，旧版仍可读。报告重试仅使用首次归档冻结及当时历史比较引用；单轮最多两次，原作业重启最多恢复近两日加当日的已捕获记录。不重读今日资产伪造旧日。

`get_daily_wealth_report` 是唯一新增统一只读工具，日期省略为北京今日，单日返回完整正文、摘要和完整性元数据；区间最多 366 日、每页 31 日，保留缺日/未归档及可比趋势。查询不生成、不写入、不回退昨日、不暴露内部快照或原账户标识。原实时 overview/manual 工具不能表达正式日键和归档状态，因此不扩充为隐式报告生成入口。读取与归档分别启用；停用生成仍可读取旧归档。

生产开关、自然调度、MCP 发现、指定「资产配置」Project/「综合财务管理」Chat 无人值守读取及推送分别验收。ChatGPT 仅展示当日 ARCHIVED 正文并核验日期/版本/hash，PARTIAL 可推，缺报不重算或推昨日；定时延迟及跨运行 exactly-once 未实测不保证。当前代码候选不证明已发布或已推送。

## 4.x 正式产品模块

WealthPilot 是 AI 驱动的个人全生命周期财富管理平台（Personal Wealth Management Platform）。产品入口为 ChatGPT + MCP + Web。以下为一级业务模块，以 [PO 正式治理台账 #119](https://github.com/song-buaa/WealthPilot/issues/119) 为准。2026-12-05 PO 确认在原 [2026-12-02 蓝图](https://github.com/song-buaa/WealthPilot/issues/119#issuecomment-7334733671) 基础上新增 4.7 收益分析，并在个人财务管理中新增 4.10 住房规划，综合财务管理最终顺延至 4.11。编号表示长期业务归属。

| 领域 | 正式业务模块 | 职责、数据权威与复用 |
| --- | --- | --- |
| 基础设施 | 4.0 MCP 架构 | 维护 MCP Server、Worker 桥接和外部工具合同。业务计算、数据与持久状态由原实现 Owner 管理。 |
| 基础设施 | 4.1 Data Center | 管理资产与账户事实、同步、分类、FX、原件及来源时钟。提供 Portfolio、U0/U1、历史事实和证据资格给上层消费。 |
| 投资管理 | 4.2 单标决策 | 复用 Data Center 证据、资产配置的政策及量化策略的方法，经 PEER、L1 Job 与报告交付单标结论。建议保留原人工执行边界。 |
| 投资管理 | 4.3 资产配置 | 负责正式来源、Policy Bundle、版本、审批及 ACTIVE。组合评估和其他消费者通过 PolicyReference 读取同一正式政策。 |
| 投资管理 | 4.4 量化策略 | 负责策略假设、研究方法、回测、S3 公司池及归档。复用权威数据和证据，向分析提供版本化方法；研究产出仍受适用范围与执行授权约束。 |
| 投资管理 | 4.5 组合评估 | 复用现有 A–F 合同，以 Data Center 的资产事实和 4.3 的 ACTIVE Policy 计算组合偏差、风险、模拟和复核；沿用原 E1 及交易边界。 |
| 投资管理 | 4.6 IPO 申购 | ACTIVE：轻量 AI IPO 投资决策助手。资产配置项目 IPO Chat 按需消费现有数据、研究、政策、组合与收益能力及公开证据；4.6 负责产品与方法治理。集中量化研发暂停，申购及卖出由用户人工执行，不改变 ACTIVE Policy。见 [能力登记](CAPABILITY_REGISTRY.md)及 [PO 定位 V2.0](https://github.com/song-buaa/WealthPilot/issues/119#issuecomment-7952882906)。 |
| 投资管理 | 4.7 收益分析 | 负责真实期间投资收益、账户/类别/标的绩效、资金流处理及收益归因。复用 4.1 的历史事实、估值与快照、原 Portfolio 历史域及当前盈亏入口；与 4.4 协作专业方法，向 4.5、4.11 提供有证据资格的结果。C 包已有确定性期间计算；数据覆盖、MCP 接入及生产业务验收独立确认。 |
| 个人财务管理 | 4.8 消费分析 | 使用原消费入库、去重、归类和分析 Owner；向综合财务管理提供有覆盖说明的支出结果。 |
| 个人财务管理 | 4.9 养老规划 | 复用既有养老关联、资产负债和已核验收入事实，保留养老金去重与资格规则；按需规划。 |
| 个人财务管理 | 4.10 住房规划 | 负责住房公积金独立统计、住房专项资金及未来购房、房产、住房贷款和还款规划。优先复用 4.1 权威资产负债事实及原 WealthService，保持住房用途资产与养老、普通投资资产的口径区分；现阶段以既有公积金账户盘点为主。 |
| 个人财务管理 | 4.11 综合财务管理 | 优先复用 WealthService、资产账本和其他模块已核验结果，提供个人整体视角。资产、负债、养老及住房资产按原身份与口径去重，沿用原账本和专业 Owner。 |

### 模块与实现的对应关系

- **产品职责与技术入口**：PEER、内部 Skill、Provider、Worker、SQLite 和 Web 是复用实现。4.0 维护协议边界，数据与业务结果以各原实现 Owner 为准。公开工具清单与技术入口见 [Registry](CAPABILITY_REGISTRY.md#mcp-工具清单)。
- **政策、研究与实际组合**：4.3 维护 ACTIVE Policy；4.4 维护 S3、策略与专业方法，方法可由正式分析上下文按需读取；4.5 A–F 用实际组合、既有 U1 和同一 PolicyReference 做判断。政策、方法、实际组合事实、研究归档与交易授权各沿原合同。
- **投资绩效与财富口径**：4.5 的 A、A3 等资产输入和正式投资分母资格继续沿原合同；4.7 负责期间投资收益与资金流、收益率及归因的产品结果，不接管 4.1 原始数据 Owner 或复制 4.4 研究方法，不将净资产变化等同于投资收益。4.11 汇总个人资产负债、收入现金流、偿债及财务健康，复用 4.1、4.5、4.7、4.8、4.9、4.10 的合格结果，沿原 WealthService 去重。整体净资产与可投资分母分别保留原口径。现有 Web「财富总览」是 4.11 的页面入口，当前 UI 名称沿用。
- **收益分析规划边界**：2027-01-01 为首个完整自然年度的拟定业务起点，2026 年底优先准备期初资产/负债、逐账户及逐标的估值和必要持续历史事实留存。各市场时点、现金流、费用及汇率资格由 4.7 联合原 Owner 设计，缺证保持 PARTIAL/UNKNOWN；不修改历史成交成本、不新增平行账本、不把现有 P5/B2 或聚合快照冒充完整期间收益能力。本蓝图不授权生产写入、同步、调度或研发。
- **住房规划边界**：住房公积金作为住房用途受限资产单独观察，不纳入养老三大支柱或普通可投资资产；住房专项资金、未来房产及住房贷款仅在实际存在并有证据时统计。房租及实际住房消费由 4.8 提供，住房资产与负债由 4.1 原 Owner 管理，4.10 负责专项规划、4.11 负责整体汇总去重。本蓝图不改变 ACTIVE Policy、现行资产分类/统计实现或授权，不新增平行账本、不启动研发或生产写入。
- **4.4 策略名称**：S8 中的 [Astar 双顶做空策略](v4.4/S8_S2_ASTAR.md) 在产品文档、研发任务和运行报告中统一使用全称。历史技术标识只用于追溯，其他研究的编号不受影响。
- **历史编号**：早期「4.3 量化策略实现」和部分「4.5 量化策略」记录归现行 4.4；历史「4.4 组合评估」及其 A–F 归现行 4.5。2026-12-05 之前的 4.7 消费分析、4.8 养老规划、4.9 综合财务管理分别对应现行 4.8、4.9、4.11；同日 #211 蓝图中的 4.10 综合财务管理亦对应现行 4.11。历史记录的原编号按记录日期及名称解释。历史版本、目录名、锚点、专业方法 ID 和公共合约沿用原标识。

## 1. 产品与组件职责

| 组件 | 当前职责 / 入口 |
|---|---|
| ChatGPT Web / iOS | 个人 Pro 的自然语言交互、相关上下文、工具选择、追问、原专业结果的最终组织与呈现。 |
| Secure MCP Tunnel | 现有个人范围连接，把 ChatGPT 接到 Mini 上的 Streamable HTTP MCP；不是业务计算或交易引擎。 |
| 生产 MCP | `pocs/chatgpt_skills/server.py`；按真实配置注册，复用原 worker 和业务 owner；可选显式prepare独立鉴权，经受保护loopback调原同步（第13节）。原读取工具不获得隐式写权限；目录名pocs保留，不表示试验部署。 |
| WealthPilot Core | 完整 `backend/main.py` / `backend/api/` / `backend/services/`、PEER四Agent、Skill 定义由 Loader 实际注册、数据源、规则/信号、专业 LLM 与报告模板。 |
| 完整 React Web | `frontend/src/App.tsx` 的 HashRouter，财富、投资账户、消费、投研、决策、投资行动等原页面与可视化；最终人工交易确认。 |
| 数据与知识 | `app/database.py`、`app/models.py`、`app/shared_sqlite.py` 与各业务模型；共享 SQLite WAL。正式投资原则以 ACTIVE Policy 为准；历史 Markdown 通过原授权文件入口只读回看。 |
| Mac Mini Prod | 原生 ARM Python / Node、launchd、完整 Web/后端、MCP/Tunnel、生产数据库及原业务服务。数据、配置、凭证、日志和备份位于代码外。 |
| MacBook Dev / GitHub | 本地开发与隔离测试 → 短期分支 / PR / Release validation → 经授权集成 → Mini 安装确认的完整 SHA，不在生产直接改业务代码。 |
| 个人历史回测研究（离线） | [research_backtest](../research_backtest/__init__.py)复用已验收的个人AV文件转换、独立Decimal账本和原生LEAN隔离runner；[资格边界](v4.3/AV_LEAN_RESEARCH_INFRA.md)。只消费不可变AV响应/事件/日历，不复制采集客户端、不导入生产Owner运行时；不是Portfolio历史收益服务或交易模型。五ETF研究PASS、严格结算PARTIAL；严格请求启动前拒绝，默认研究模式不得替代。 |

P1–P5 均 DONE：资产负债查询、明确交易预填链接、单标决策、组合评估、当前持仓收益分析。Web/iOS 读取与分析、MacBook/iPhone 交易预填均已实际验收；P2 新入口首次真实券商提交/成交仍未验收。P5 完成的是现有持仓账面盈亏能力，不包含完整历史收益归因。

Binance Spot 只读接入沿原SyncExecutor → Repository → PositionUpsertService/B2事务 → U0/U1 → 原Web/MCP，不另建同步或财富Owner。UID绑定原Portfolio，BTC现货、原生USD现金与USDT原币分开；账户权限组与Key权限分离，缺报价资产数量/UNKNOWN沿原Run及observed_rows质量投影保留，不写伪零估值；USDT仅用批准美元等值约定，成本与源有效时间缺证保持UNKNOWN。四列nullable快照迁移为原CLI显式stage，默认不启用、不自动DDL。配置、证据、B3/C身份及首次接入边界见[Binance合同](BINANCE_SPOT.md)。实际账户覆盖、同步状态与来源质量以对应 Run 为准。

WP-286 R03 修订同一入口的[钱包估值口径](BINANCE_SPOT.md#登记钱包估值)。原 Spot 库存仍供策略取可用量。账户估值沿同户 [Run 钱包核对](../backend/services/broker_sync/binance/wallet_valuation.py)按底层币种汇总现货、活期及 U 本位净权益，LD 只作凭证。原 MCP 查询按账户引用与全量共用该账本。分类、策略资金归属、期间本金和正式收益仍需各自独立证据。

## 2. 生产调用关系

### 统一规划与能力消费

PEER 是统一的工作方法。理解目标并规划、执行、表达、复核可按任务合并完成，简单查询无需四个 Agent 或四次模型调用。下表按职责划分，沿用原业务 L1–L5、专业研究及证据分级的各自定义。组合评估不另设客户端 L1–L4 决策等级或平行规划器。

| 职责 | 边界 |
| --- | --- |
| 用户目标与上下文 | 当次问题、角色和偏好限定目标。历史对话仅供参考，正式决定与状态按原记录核验。 |
| 应用层 Agent | ChatGPT 负责全局 Planning，选择分析深度、跨模块顺序与停止点，综合结果并复核时点、单位、覆盖、冲突和授权。 |
| Thin MCP | 提供能力发现、输入合同、权限检查、路由与安全投影。实际可用性以部署、启用状态和客户端可见合同为准。 |
| 专业能力 | 原 PEER 负责适用的专业研究。独立能力可直接调用既有 Skill 或服务，例如 S3 公司池复用研究 Skill，S5 可单独读取历史，组合模拟可直接计算。 |
| 权威事实与规则 | 4.1 提供数据与资格，4.3 ACTIVE Policy 提供生效政策。原 Evidence、Skill、Service、Provider 与持久记录承载证据、计算和状态，应用层不得自行放宽门禁。 |

**两层 Planning 的交接。** 应用层先判断是否需要专业研究，按既有合同传递限定问题、标的身份、时点与必要历史，在授权范围内委托。原 Planning 在子任务内澄清、路由和选择专业步骤，专业表达与复核仍由原链路承担。应用层核对结论对整体目标的适用性，不重复生成同一份专业研究。Web 直接发起专业对话时保留原意图识别和澄清，无需先经过 ChatGPT。

**深度与停止条件。** 查事实用最小查询，给定输入的试算走确定性服务。先核对已有结果的对象、范围、时效、方法版本和证据资格，进行中的任务先查状态。证据足以回答即停止。仅当缺口可能改变结论且已有相应授权时，补做最小必要研究。缺证或不可用时给出可支持的结论和限制，不自动同步、重提付费任务或写入。

### 主要调用路径

```mermaid
flowchart TB
  Goal[用户目标与业务上下文] --> Chat[ChatGPT Web / iOS：全局规划、综合与复核]
  Chat --> Tunnel[个人 Secure MCP Tunnel]
  Tunnel --> MCP[Thin MCP：发现、合同与路由]
  MCP --> Pool[S3 公司池 Worker] --> Research[研究 Skill 与工件]
  MCP --> Calc[独立试算与业务服务]
  MCP --> ReadWorker[P1 只读业务 worker]
  MCP --> AnalysisWorker[P3/P4/P5 独立分析 worker]
  MCP --> URL[P2 显式 prepare：纯参数校验 / 预填 URL]
  ReadWorker --> Wealth[原 WealthService / PortfolioService]
  AnalysisWorker --> PEER[原 PEER 专业子任务：Planning → Executing → Expressing → Reviewing]
  PEER --> Skills[内部Skills及原Service / 数据加载 / 规则 / 信号 / 研究 / 专业 LLM]
  Wealth --> DB[(共享 SQLite WAL)]
  Skills --> DB
  Skills --> Providers[原行情 / 研究 / 知识源，可降级]
  PEER --> Result[原结论 / 结构化数据 / 证据 / 质量]
  Result --> MCP
  MCP --> Chat
  URL --> Browser[MacBook / iPhone 私人 Web 链接]
  Browser --> Web[完整 React Web]
  Web --> API[完整 FastAPI 业务 API]
  API -->|专业对话| PEER
  API --> DB
  API --> Draft[原草稿 / 策略 / 风控 / 人工最终确认]
  Draft --> Broker[原 OrderManager / ExecutionBatch / BrokerAdapter]
  Broker --> Status[原订单状态与交易记录]
  MCP --> E1Read[E1 Thesis / Review / due只读投影]
  MCP --> E1Bridge[E1研究预览与本次用户确认保存]
  E1Read --> E1DB[(独立私人E1库)]
  E1Bridge --> E1DB
  Manual[显式opt-in及授权手动扫描] -.-> Monitor[原E1到期与SEC复核发现]
  Monitor --> E1DB
```

图中为可选路径，具体启用与验收状态见原能力条目。MCP 分析入口单次委托原专业链路，多轮相关历史由 ChatGPT 传入。客户端可能重复请求，单次委托不保证跨请求去重。

## 3. MCP 工具与权限

现行工具名、各入口的业务 Owner、权限、条件注册和最近启用证据统一见 [MCP 工具清单](CAPABILITY_REGISTRY.md#mcp-工具清单)。详细协议合同由 [Server](../pocs/chatgpt_skills/server.py) 及相应适配模块定义。真实配置在 Mock 交易工具注册前返回。显式 prepare、付费研究和独立私有写入各沿原权限机制，最终交易确认仍在 Web。

美股扩展时段查询由原 `get_market_quote` 的可选 `session=current` 进入 4.1 QuoteService。QuoteService 复用固定版本的 IBKR 历史行情 SDK 和原只读 Adapter，短时连接本机 Gateway，关闭启动账户下载。原执行池约束并发，使用纽约交易日历分别投影当前时段完成的分钟 K 线与最近正式收盘。省略参数或显式 `regular` 继续走原行情合同，投资执行、历史 K 线和严格 PIT 各自沿原数据链路。

独立金融数据查询由 `get_market_data` 经普通 Worker 调用 4.1 既有 Alpha Vantage 请求和端点 TTL 缓存。每个标的只访问所选端点，报表期间和 ETF 截断在本地投影。保留逐标状态、来源时点及原专业证据资格，详见[能力登记](CAPABILITY_REGISTRY.md#mcp-工具清单)。该入口无模型调用及账户业务写入，生产启用与 ChatGPT 验收以发布证据为准。

正常异步单标结果的 `stage_diagnostics` 只记录 Planning、Executing、Expressing、Reviewing 的安全阶段状态及专业结果资格。`missing_stages` 可标识已完成阶段后的结果资格失败。阶段无回执时保留未观测状态，空数组不代表专业分析成功。

### S7 共享预算

4.5 负责 [S7](../backend/services/execution_plan/rebalance.py)。[MCP](../pocs/chatgpt_skills/execution_plan.py) 仅在原 Policy 环境注册 `evaluate_rebalance_budget(request)`，服务端绑定组合，读取 ACTIVE 的 etf_internal 并在返回前复核。仅 us_equity_etf、USD、QQQ/VOO/SPMO。纯偏差用原配置入口，未分配的新钱先判断用途，单标分批仍用 S6。需要全组合影响时，以有据现金引用和共同组合事实另调 D 比较明确动作。S7 不为 D 签发现金证明。

- 输入 values 为同一基准的持仓市值，含已成，不含挂单。缺项传 null。budget 是本任务含费原始总帽，allocation 为其中的硬上限，adjustable 才另列一手余款调整。funding 限同账户已核 BUY，成交、活动剩余各自按引用去重，分别提供含费成本，空数组须已核无记录。剩余预算与扣冻后已交收净现金取小。未提供 funding 仅算假设，显式缺证不重复分配。挂单仅预留，不替代已成。
- continuous 用单边比例费率。A 按目标，E 按入金后的正缺口。用户明确允许卖且给出期限或带宽时才比较 G 中点及 F 完整回归。给出带宽才求 minimum。若净增加 u，卖额同时覆盖超上限金额和低于下限金额扣 u 后的差额。用精确分数验证，展示近似不可直接判定达标。入金期数仅在固定价格、明确等额入金假设下有效。期限不证明能成交。
- fixed_fee_units 另以零比例费的方案拆分，复用 S6 取整并按非空腿收固定费。买入限价控量，参考价试算，价差单列预留。卖出底价未达阻断，卖款仅假设交收。buy_stress 仅对只买路径按显式压力价重估，保持原美元分配。分别披露实际 ETF 子组合偏差、含余款偏差和未满足条件，不按余款排名。
- 全部结果仅为条件试算。无 Worker、模型、同步、存储、账户写入及交易权限。[协议验收](../pocs/chatgpt_skills/test_policy_protocol.py) 与 [合成案例](../tests/test_s7_rebalance.py) 独立于上线后的实际用户验收。

### S6 执行计划试算（4.5，候选）

现有 MCP Server 直接将显式输入传入 [S6](S6_EXECUTION_PLAN.md)。客户端按需从已有只读入口取得证据，服务端仅做确定性计算。复用 execution_batch 整单位向下取整，不经过旧 Web 生成、确认或交易链路。D 继续负责组合后果，E/F 继续负责决定与复核。无新服务、状态、依赖或后台调用。

## 4. 原 PEER 与内部 Skills 保留

| Agent | 职责 | 代码 |
|---|---|---|
| Planning | 专业任务内识别意图、标的并澄清，选择 position_single / position_multi / portfolio / general 路由。`selected_skills` 为声明，实际执行以 Executing 的 `route` 分支和调用记录为准 | `backend/agents/planning_agent.py` |
| Executing | 经 invoke_skill 装配持仓、纪律、知识/研究、行情和信号，沿用原支持范围及 fallback | `backend/agents/executing_agent.py` |
| Expressing | 原 Prompt / 专业 LLM 推理、结构化结论及流式报告；保留新建仓模板和 actionable 规则 | `backend/agents/expressing_agent.py` |
| Reviewing | 原必填/格式硬校验、模型评分与 pass/warn/fallback 策略 | `backend/agents/reviewing_agent.py` |

Web 继续 `decision_service.run_chat_stream` → `decision_service_v3.run_chat_stream_v3`。MCP 的薄适配直接调用后者，收集原 SSE 最终文本及 result callback 的结构化结果，不请求本机 FastAPI。原默认 Web API 行为保留。

`skills/wp-*/SKILL.md`有14份；本轮只运行SkillsLoader.discover，成功13项。`wp-action-planner`的YAML frontmatter解析失败，但[Web原端点](../backend/api/action.py)直接调用plan_actions，不依赖Loader；其function_call定义无tool_name也不是通用invoke路径。14项契约、Owner、调用关系和成熟度见[Skill矩阵](v4.3/UNIFIED_INVESTMENT_DECISION_ARCHITECTURE.md#5-全部内部skills能力矩阵)。内部Tool分派表18项与MCP18项不同，wp-fetch-kline等append标记不计入Skill。Planning选中、manifest描述、实际invoke与Service直连分别留证。


源码路由补充：`wp-reasoning` Loader只支持general_chat，其他研究由Expressing直接调用原llm_engine；citation_rules_applied不证明SKILL全文动态注入。单标与组合复用原PEER及AllocationService；position_multi逐公司循环并组合，不是已实现的版本化目标池/质量估值排序。业务L1对应政策片段，L2对应Portfolio/U1及数据，L3对应Skills/计算，L4对应综合推理/复核，L5对应E1、原授权执行及历史反馈；PEER/MCP跨层。正式政策由 ACTIVE Policy Bundle 提供，经 PolicyReference 供各消费者引用；跨策略的资格按具体方法和证据判断。

投资辅助决策证据 v2.0 由[原签发方法加载器](../backend/services/investment_policy/execution_timing.py)独立校验。原 MCP 政策上下文以可选意图提供同一原文指引，单标及组合复用原上下文绑定，PEER/L1 只加载适用的短指引。模型及客户端分别保留正式政策、专业分析与辅助观察的资格；查阅方法不触发市场、付费研究或交易请求。历史报告保存当次方法，发布与签发追溯见[正式签发记录](INVESTMENT_DECISION_EVIDENCE_V2_0_RELEASE.md)。

正常异步L1沿原Worker使用一次性进程，统一600秒研究/660秒IPC（可由同一运行策略调整），最终帧在executor join前flush；父进程有界回收该子进程。Expressing前的合格证据由原Owner内存保留，局部推断失败返回明确facts-only partial，不保留未Review模型文字；同步/其他读取及E1不扩展。详见[可靠性合同](V42_IMPLEMENTATION.md#正常异步-l1-可靠性2026-10-29-开发候选)。

分析 worker 使用 SQLite mode=ro、query_only 和 authorizer，保持进程退出前只读；显式临时分析模式不写 Web 会话或图 checkpoints、不执行交易意图解析。复用既有分析 Python / Provider 配置与工作目录。退休的向量索引不再是启动或恢复的依赖。相关实现细节见 [P3/P4/P5 适配记录](WealthPilot_4x_P345_Analysis_Skills.md)。

生成模型配置和 API 适配统一由 [app/llm_config.py](../app/llm_config.py) 维护，原客户端/PEER/Skills 仍为调用入口。正常候选使用 Sol/Luna；显式 legacy profile 才可回滚，Provider 失败不切旧模型。此 owner 仅管理模型请求，不赋予证据资格、可信目标或交易权限。 [观测元数据](../app/llm_observation.py)只沿原 PEER 与隔离进程收集/投影匿名运行字段，经原 SSE/MCP/Explain 传递；不建表、不开放原文日志、不参与资格或交易判断。调用矩阵、API/ARM 兼容及有限 A/B 限制见[升级记录](GPT6_MODEL_UPGRADE.md)，用户报告38c3faf已部署、真实三标仍BLOCKED。仅验收专用进程复用原PEER和[发送前预算](../app/llm_acceptance.py)，不将其并入生产计费/资格owner；原账本可在显式操作员授权和摘要绑定下追加一次LI独立复验，历史claim与累计24次/USD3不变，无snapshot单标入口，不恢复三标循环；范围与固定视图方案见[4.2记录](V42_IMPLEMENTATION.md#最终真实验收阻断定点收口2026-10-23独立-pr-候选)。

### S3 公司池 Research Only

[Phase 2 跨资产研究](v4.3/S3_PHASE2_CROSS_ASSET.md)继续复用公司池作业及归档合同，以当次 ACTIVE Policy 解析已批准的研究范围。

一期产品入口：[可选公司池MCP](../pocs/chatgpt_skills/company_pool.py)以原PositionJobs、BusinessClient隔离Worker调用decision_service_v3.run_company_pool_research→invoke_skill→[薄研究适配](../backend/services/s3_research_entry.py)→原S3。显式私人archive-root启用start/get/read三项；只有start写研究归档。无业务/E1数据库、持仓或订单访问，不改原position_multi路由，不新增Agent编排；确定性Skill不声称四Agent专业审查。2026-11-01 PM确认一期`WEALTHPILOT_S3_V1_RELEASED`，生产`0ce2e392e9e76f43802d749788a1ed3a9c311848`已完成真实ChatGPT start→get→read：六公司6/6保留、AAPL/NVDA两家合格可比，其余保留具体UNKNOWN及不可比原因；冻结工件独立读回`verified=true`。仍为Research Only，无持仓使用、订单、交易或正式组合配置授权；结项依据与非阻断维护项见[S3一期结项](v4.3/S3_A_IMPLEMENTATION.md#一期正式结项2026-11-01)。

S3-D已由PR #77集成：[真实池适配](../backend/services/s3_pool_research.py)和[采集包装](../backend/services/s3_pool_capture.py)沿原内部CLI执行显式公开读取或冻结来源重用、同点核验、透明研发候选参数、原质量/估值/分档、内容寻址保存。原AV Owner共享纯日线/拆股解码，严格身份模式仅opt-in；不增加行情源、TTM计算、Agent Runtime或生产入口。recalculate只复用已冻结决策时点，不能以历史日期新抓未来材料。

[内部S3入口](../scripts/s3_quality_valuation.py)在显式冻结工件上复用Evidence.assess与financial_research.build；[S3纯计算](../backend/services/market_data/quality_valuation.py)新增四底线、五年盈利情景、分档与敏感性，[冻结适配](../backend/services/quality_valuation_research.py)仅写显式本地研究工件。复用E1 canonical序列化但不打开E1/业务库，不新建Agent或生产端点；配置优先级UNKNOWN。原SEC/TTM/价格资格Owner不变；S3-B已集成，在原SEC parse_companyfacts中显式opt-in瞬时/YTD语义，原Evidence以独立来源证明投影quality事实，原financial_research.build_quality做期间对齐和现金/平均权益算术，[有限质量规则](../backend/services/market_data/quality_evaluation.py)只解释原Owner输出。采集入口与季度/TTM算术仍为原Owner；S3-C沿原SEC收口UTC/工作日/晚间资格上界及直接目标类别EPS，不把注册证券数量或同额EPS当作股份换算证明。正式原文核验真实accepted与官方filed，S3不复制解析/时钟/股份规则。交易资格不变；源码及冻结样例不等于生产PEER或策略有效性。方法、合同及限制见[S3-A](v4.3/S3_A_IMPLEMENTATION.md)。

## 5. Web 交易、数据库与任务

普通单标 P2：ChatGPT 明确参数 → 只读 URL → `/#/action?...` → 原 ActionDraftCard / ConfirmOrderDialog → ActionDraft / SymbolStrategy / RiskEngine / OrderManager / BrokerAdapter → 原订单状态/记录。打开链接与预览不是最终交易授权，用户必须在 Web 亲自确认；不得将 Mock 成交当实盘成交。

IB01 预算变体已在后续 main 迭代统一到 ActionDraftCard 参数编辑和 ConfirmOrderDialog 最终确认，底层仍复用 Batch。PR #10 起支持的链路为：原可信 LSEETF/USD 合约、SMART 执行身份 → Typed Trade Intent → ExecutionBatch → 原 Web 最终确认，保留资金、行情、WhatIf、幂等和交易开关。该兼容修复的合入或部署本身不证明新入口已经真实成交。普通单标路径和原交易规则保留，见 [P2 记录](WealthPilot_4x_P2_Web_Trade_Link.md)。

完整 FastAPI 后端负责原 REST/SSE 和业务写入。原非 Demo lifespan 包括孤儿订单扫描、OrderPoller、北京时间 22:00 同步和 15 分钟触发评估（`backend/main.py`）；本轮文档没有新增或启停这些任务。代码具备任务不代表每个券商 Gateway、定时成功或全部设备恢复事项已验收；任何后续启动/重启须核对实际任务、券商配置与授权。

Web / 原同步服务受控写同一生产 SQLite WAL；MCP 每请求只读事务读取已提交数据。Web 原财富 summary 的聚合快照写入继续保留；MCP 复用只读计算，不能照搬该写入入口。共享契约校验路径/属主/文件身份/schema/Portfolio/WAL，合法业务更新不再与历史迁移 SHA 比较。历史 migration-reference 与备份摘要只作迁移/恢复证据，不覆盖运行期财富状态。使用 SQLite Backup API 一致性备份和经验证恢复路径，不直接复制活动库；回滚代码前核对共享模式，不盲目换回 0400 固定副本。见 [共享库历史实施与回滚](WealthPilot_4x_Web_Data_Sync_Batch1.md)。

### 4.9 三大支柱统一资产视图 V1.0

[WealthService](../backend/services/wealth_service.py) 直接读取现有 WealthItem 登记与 Portfolio 下明确标记为「养老」的持仓。基本养老个人账户、企业及职业年金、个人养老金与商业养老保障按登记类型归入三支柱。第三支柱分列个人养老金与商业养老保障。计量使用已登记的 CNY 金额和原币事实，各支柱占比以已知登记金额合计为分母。来源日期、登记核实时间和时效分别保留。总额可能混合账户余额、产品登记价值及保费，商业养老险缺少结构化金额语义时保留 UNKNOWN，年金已归属额也需独立证据。登记名称承载已有地区或产品信息。 已经明确确认累计实缴保费基线与单笔归属的商业养老险沿原银行事件审计回执投影 `cumulative_paid_premium`；仅证据确切、绑定目标保单的新增缴费及关联原缴费的有效退款影响登记参考金额。原现金事实只记一次，累计保费不代表现金价值、可支配资产或收益，不进入核心净资产及正式投资计量；扩展登记养老金额仍为混合参考。

持仓金额关联沿用 `already_investment_accounted` 的金额级证据。登记在三支柱下只累加一次。普通投资、公积金、房产及住房贷款均在范围外。只有「养老」标记、缺少支柱或重叠证据的持仓单列待核，排除在登记合计之外。现行财富汇总和投资分母继续使用原入口与原规则。

[原 MCP Reader](../pocs/chatgpt_skills/reader.py) 在同一只读事务中调用投影，沿用共享 SQLite 和 Last-good 来源检查。覆盖始终待核实，空登记返回 `no_records`，查询失败返回 MCP 错误。候选通过 `get_retirement_overview` 提供给 ChatGPT，生产发布及客户端发现单独验收。

## 6. 生产运行与版本

4.1历史验收生产代码为`e0df7211f462f07ec0147f40e84f65321d0f6b50`（用户确认的2026-10-22验收）；国金Run198/199与asset-view:v1:64一致性、双次LaunchAgent加载证据见[结项记录](releases/v4.1.md)。后续文档提交不代表部署。以下端口/组件说明来自2026-10-16历史观察，未经本轮重测，不据此宣称全部健康状态实时有效。

历史公开运行记录中，Mini 完整 Web 监听 loopback 8790、后端 18790、MCP 8788；现有 Secure MCP Tunnel 连接 MCP，Tailscale Serve 私人 HTTPS / 原生 SSH 转发连接 Web。四个原 launchd label 分别为 `com.wealthpilot.full-web`、`com.wealthpilot.full-backend`、`com.wealthpilot.readonly-mcp`、`com.wealthpilot.secure-tunnel`。系统级 job 的业务进程使用原运行用户；不把管理员切换校验进程误当成数据库属主进程。

2026-10-16 只读核对：完整 Web/Core/MCP 启动入口引用 `8b648db4cf7c714cd43eef0d4e437f22d061eae6`；四个 job 运行、Web/后端 health 为 HTTP 200。MCP 仍复用旧 SDK 环境和既有分析资产目录，全局 current 仍指向历史 release；这些不是业务版本回退的证明。版本边界和证据限定见治理文档，不因文档提交自动切换任何组件。

GitHub 为主要发布路径：固定完整 SHA、main ancestry、正式合并 PR 与受验 Git Tree → 原生依赖 → 预检 → 授权切换 → 组件健康 / 原功能 / Web/iOS 实际验收；失败恢复启动入口，保留生产数据、配置、凭证和原备份。离线包只作应急。历史 [PoC03](WealthPilot_4x_Phase1_PoC03_MacMini_Deployment.md) 和 [Batch2](WealthPilot_4x_Web_Data_Sync_Batch2.md) 不能再被解读为“当前只能部署受限 Web”或“Mini 禁止完整后端”。

<details>
<summary>历史架构基线（2026-10-22 至 2026-10-31）</summary>

> 2026-10-31 P3-C3-A：用户报告生产`5571087ac4ab41978e7019c7ccbbc42b197d15c2`已完成LEGACY兼容部署及原18工具验收，政策表仍不存在；本轮未连接生产独立重测。[显式Schema安装器](../backend/services/investment_policy/schema_install.py)为本地候选，复用原共享Owner及政策DDL，事务安装后原子更新契约指纹，不创建Bundle或激活。后续采用[一次连续上线Runbook](v4.3/POLICY_SCHEMA_INSTALL_RUNBOOK.md)，Stage/Validate后集中一次用户确认再连续审批/激活，不新增部署平台。

> 2026-10-30政策P1/P2本地候选：[统一Owner及迁移边界](v4.3/INVESTMENT_POLICY_P1.md)。用户已批准两份私有Markdown内容；代码提供确定性派生、不可变Bundle和只读契约；[P2](v4.3/INVESTMENT_POLICY_P2.md)接入原Web/PEER/MCP/Allocation，默认LEGACY、合成ACTIVE隔离验证，未部署或真实激活。P3-A已在私人收据取得部分现役政策文件/API事实，不代表所有缓存/schema/索引已核验；[P3-B](v4.3/INVESTMENT_POLICY_P3B.md)提供本地正式审批发布及隔离迁移候选，R1已补专用共库权限适配但尚未生产启用，真实备份及外键资格仍须独立判定；实际资产资格不足继续UNKNOWN。

> 2026-10-30定向映射：代码基线main `4efcd14f3ff1dccaa69b625c4c7465bf4ca8d943`。本轮只读源码/Skill发现及文档更新，不访问生产。五层目标与真实缺口见[统一架构](v4.3/UNIFIED_INVESTMENT_DECISION_ARCHITECTURE.md)，不替换PEER，也不等于Evidence资格L1—L4。以下旧部署时间点是历史证据，不保证今天实时状态。

> 2026-10-23：用户报告4.2已部署 `b6b5a17bb589b8e82d1d655880c45f0675cef984`，三标首轮真实投研未通过。本轮仅代码修复，不重新核验或操作生产。以下4.1记录保留为历史证据。

> 2026-10-22：4.1 **RELEASED — 已完成生产交付**。验收生产代码固定`e0df7211f462f07ec0147f40e84f65321d0f6b50`；本次仅文档收口，不变更生产。模块/PR、受控生产Run及持续观察见[4.1结项](releases/v4.1.md)。各批历史开发基线保留在原实现文档，不作为当前发布状态。

</details>

## 7. 数据质量与验收边界

- P1、P3/P4/P5：ChatGPT Web 和真实 iOS 分别完成调用，不能用同步聊天记录或本地测试代替手机实测。P2：MacBook/iPhone 预填 PASS，新入口首次真实券商提交/成交未验收。
- 来源失败、日期未知、过期、研究来源未验证和正式政策不可用保留 partial/unavailable；查询时间不是估值时间。synthetic=false 表示非合成测试模式，不能证明全部研究、行情或估值实时可信。演示 fallback 不包装为实盘证据。
- 单标权重采用聚合投资持仓；AllocationService 配置快照采用正值且已分类投资持仓，未知分类金额单列；两者都不是完整个人财富，也不额外注入实时现金。配置默认目标和 DataLoader 默认画像不是已验证的个人设定。
- 原P5当前账面盈亏保持独立；B2新增基于真实历史事实/覆盖证据的条件归因。两者均不能证明策略长期有效，缺源不能输出完整历史收益。
- 部分 Gateway / 数据源尚未配置或可用；私人 Web 的代理路径、外部网络、设备重启/退出恢复等按独立证据记录，不从功能收口推导全部 PASS。
- PoC02 凭证展示事故继续保留历史 FAIL；后续撤销权限检查单列，不抹除事故。私钥、Key、账户敏感字段、真实数据库和财务 payload 不进 Git 或公开报告。

真实历史补源、U2 自然成交、国金自然双窗口及账户产品证据分别按现有发布验收记录追踪。


## 8. 分层依赖与数据权威

依赖方向：ChatGPT / React 展示 → MCP / REST / SSE 适配 → 原业务编排与规则 → 券商/市场/知识适配与持久化。前端可以显示结果和收集人工确认，MCP 可以校验协议参数；两者不另算投资建议、执行资金或券商状态。业务模块跨层复用必须显式传递账户/来源/单位/时间，不从 UI 文案反推事实。

| 业务事实 | 权威来源 / owner | 读取与派生边界 |
|---|---|---|
| 已有投资持仓与账户归属 | [Position / Portfolio](../app/models.py)，由导入或 [broker_sync](../backend/services/broker_sync/position_upsert_service.py) 更新 | [PortfolioService](../backend/services/portfolio_service.py) / [analyzer](../app/analyzer.py) 聚合；本地快照不冒充实时券商账户。同步对账按 broker/account/source 范围，不能仅凭 ticker 跨账户覆盖 |
| 券商实际订单、成交、实时资金 | 原 [IBKR](../backend/services/action/brokers/ibkr.py) / [Tiger](../backend/services/action/brokers/tiger.py) 返回的证据 | OrderManager 对账并持久化；本地状态是观察投影，失败/unknown 不推定无订单。执行资金另走 Batch 的新鲜原币 snapshot / cash ledger，不从财富净资产反推可买金额 |
| IBKR 展示现金 | adapter `get_account_info` 的逐币种 CashBalance，经 [IBKRPortfolioAdapter](../backend/services/broker_sync/snowball/adapter.py) 转 CASH 持仓 | 排除 BASE 折算重复，沿用历史 broker=snowball / source_channel=ibkr，不新建第二套 IBKR 持仓；展示现金与可执行预算含义不同 |
| Tiger 展示现金 | [TigerSyncService](../backend/services/broker_sync/tiger/sync_service.py) 读取逐币种 cash_balance，和持仓同 run 原子持久化为 CASH | U0 已移除 Portfolio/Web/MCP 的读时券商现金旁路与虚拟现金追加；不累计 BASE。缺源保留 last-good，不当成余额 0。零/负原币现金保留；执行预算仍走原交易资金权威 |
| 个人财富及负债 | [WealthService](../backend/services/wealth_service.py) 的手工 WealthItem + 原 Portfolio 投资汇总 | 沿用 included_in_net_worth / already_investment_accounted 去重，养老金仅金额级。不能在财富模块复制持仓/收益权威；WealthSnapshot 是财富汇总快照，不是交易账本 |
| 汇率、币种与分类 | [FXService](../app/fx_service.py)、[canonical classification](../backend/services/instruments/classification.py) | Web 金额字段与 MCP 最小单位契约分开（overview scale=2；details CNY 元/原币字段见契约）。secType=STK 不证明 Equity，未知分类保留 UNKNOWN，禁止前端/MCP 再映射一套分类 |
| 配置/专业分析 | [AllocationService](../backend/services/allocation_service.py)、[原 PEER](../backend/services/decision_service_v3.py)、原 Skills 与模板 | 正值已分类投资持仓配置分母、单标投资权重和完整财富分别解释。ChatGPT 组织原专业结果，不替换其数值/证据 owner |
| 当前收益 / 历史范围 | 原[当前表现](../decision_engine/llm_engine.py)与原Portfolio域[历史事实/归因](../backend/services/portfolio_history) | 当前账面盈亏与B2移动平均/券商原口径分开；execution、费用、独立期初/覆盖和历史FX决定可计算范围。OrderRecord不充当完整历史源，不把财富快照当收益账本 |
| 投资政策与历史资料 | 正式 [Policy Runtime](../backend/services/investment_policy/runtime.py)、[历史 Markdown](../knowledge_base/README.md) | 历史资料不会被默认为政策；现有 Evidence 与研究归档继续使用原入口 |

Web `wealth_service.get_summary` 会记录聚合快照；MCP overview 通过 [readonly reader](../pocs/poc02_wealth_mcp/reader.py) 复用只读计算，details 经 [reader](../pocs/chatgpt_skills/reader.py) 读取存储持仓及质量。所谓“最新状态”仅表示当次读取的已提交业务状态，必须同时看来源同步时间、失败记录与质量；调用时间不能冒充估值时间。

## 9. 交易对象、状态与同步职责

| 对象 / owner | 负责 | 不得承担的替代职责 |
|---|---|---|
| [ActionPlanner](../backend/services/action/action_planner.py) / [ActionDraft](../backend/services/action/models.py) | 分析后的可编辑建议草稿；确认后形成 AllocationIntent / SymbolStrategy | 草稿确认不是券商最终下单确认，不持有券商真实成交权威 |
| [Typed Trade Intent](../backend/services/trade_intent) / [ExecutionBatchService](../backend/services/execution_batch/service.py) | 结构化理解确认、Batch/Leg、可信合约、报价/WhatIf、原币现金/费用/安全垫、版本哈希、顺序及幂等/恢复 | 不替代 OrderManager，不从财富总额推算购买力，不宣称多腿 broker 提交具备数据库原子回滚 |
| [OrderManager](../backend/services/action/order_manager.py) / OrderRecord | 草稿/策略/订单生命周期、原适配器提交；B0 durable claim 与 `apply_broker_observation` 统一订单/累计成交及 Leg/Batch 投影，详见第 11 节 | 不等于持仓同步服务，订单成交数量不得直接合成账户现金和持仓真值 |
| [OrderPoller](../backend/services/action/order_poller.py) | 按订单 owner/券商恢复，包含无 ID 的 SUBMITTED/UNKNOWN；每单提交，缺 ID/NOT_FOUND 不撤销或补单 | 不是完整账户同步；`scan_orphan_orders` 是启动恢复动作，启动完整 backend 不是无副作用只读检查 |
| [SnowballSyncService](../backend/services/broker_sync/snowball/sync_service.py) / [PositionUpsertService](../backend/services/broker_sync/position_upsert_service.py) | IBKR 分支读取真实持仓及现金，存成功 snapshot，再按账户/来源对账写业务 Position | 读券商并不代表只读本地 DB；失败不得先清空业务表；MCP 按需同步须经私有 Backend 桥和明确账户授权 |

当前存在两种执行入口，共用原底层订单权威：普通 ActionDraft → SymbolStrategy → OrderManager；Typed Intent / IB01 budget → ExecutionBatch / ExecutionLeg → SymbolStrategy → OrderManager。二者是现有职责分工；本轮不合并或新增交易体系。B3已完成交易交互交付；实际交易资格仍按当前账户/标的证据及原最终人工授权逐次判断，不能只证明Batch对象存在。

**成交与资产同步分权**：B0/U0/U1 原本没有成交后同步消费者，旧[模拟验证](GOVERNANCE_VALIDATION_REPORT.md)保留当时证据。U2 在原观察事务记录进度，原 OrderPoller 在订单事务结束后调用原 SyncExecutor，复用 Run claim/fence/Upsert；只有数量/身份与原币现金/实际费用覆盖核实才报告 SYNCED（第 14 节）。订单 filled 仍不等于资产已同步，未证实必须披露。

生产U2的`get_trade_and_sync_status`只读投影已有订单和同步事实，不刷新券商、不重发；原Mock状态查询不能冒充生产只读合同。已有投资详情读取已发布持仓，不能据此承诺成交后即时更新或主动推送。 活动委托候选 `get_open_orders` 通过原受保护 Loopback 桥按需读取 IBKR、Tiger 及 Binance BTCUSDT Spot，沿用原账户绑定和只读客户端。结果按券商独立给出查询时点、范围、剩余量和覆盖，缺失与查询失败不得解释为空或成交。挂单只用于条件模拟，不能增加真实持仓或可用资金。

## 10. 架构扩展和变更规则

- 新入口先检索[能力索引](CAPABILITY_REGISTRY.md)与代码；复用现有 owner / adapter / 模型。业务规则只留一个权威实现；如必须平行建设，先在现有设计/PR 记录原因、权威归属、迁移/退出和人工批准，不先落代码再补论证。
- 跨模块必须说明输入/输出、读写方向、账户/币种/单位/时间与失败语义；同步不能反向调用 MCP，MCP 不成为定时器或交易引擎。
- 架构/口径/状态权威变化同 PR 更新本文与对应契约；Registry 的具体维护触发条件及无能力变化豁免见[治理规则](PROJECT_GOVERNANCE.md#registry-维护检查)，不在本文重复定义。重要架构决策在原专项设计或 PR 留可追溯记录。
- 代码可验证关系与生产运行事实分开。对未知事件可靠性、源数据完整性或部署状态写待核实，不能凭接口 PASS、历史测试数或 CI 填补生产验收。详细流程见[治理文档](PROJECT_GOVERNANCE.md#9-标准开发流程与风险分级)。

## 11. B0 已合入的代码边界

B0 已合入上述 main 基线，用户已确认正式生产部署；本轮不重复运行生产探测。最终机制与隔离证据入口见 [B0 实现说明](B0_IMPLEMENTATION.md)，显式 Schema 迁移、停止条件和回滚见 [生产 Runbook](B0_PRODUCTION_RUNBOOK.md)。第 8、9 节的职责划分保持不变，以下 B0 规则覆盖其中旧实现细节。

OrderManager 的 `place_order` 在独立短事务提交 durable UNKNOWN 认领、不可变授权和 OrderRecord/ExecutionLeg 关联后，才调用原适配器。`apply_broker_observation` 复用原状态机统一首次回包、轮询、对账、取消和恢复；OrderPoller 按实际券商/owner 每单提交。缺 broker ID 或 NOT_FOUND 不自动撤销、补单。OrderRecord 和原状态机仍是唯一订单权威，没有新增平行交易服务。

观察投影在 I/O 后取得短写事务并刷新全部关联缓存，以最新数据库事实归并；撤单/查询网络异常也走此入口。IBKR 已可能发送后的本地异常保持 UNKNOWN。相同请求重读必须匹配当前 owner、稳定 key 和完整参数；Batch 剩余腿的外部重审结果在版本/linked/账本 CAS 后才能落库，不改变并发已提交的腿。

同步对账以 Portfolio/broker/account/source 为完整 scope；完整物理账户只映射一个 canonical Portfolio，IBKR 持仓继续复用 snowball 通道。旧 owner/key=NULL 不视为新的发送权限或归属证据。LSE 身份沿用 trusted conId/币种/上市行，历史订正必须有 owner 和整行 CAS 证据，不能靠 USD 推断 US。

共享模式启动只验证已迁移结构和原严格契约；不自动 DDL 或创建默认 Portfolio。风险警告统一沿用原 RiskEngine，缺数据显式说明；硬交易门与原 Web 最终人工确认保留。B0本身不承担成交同步消费者；4.1已由U2沿原Poller/Executor接通（第14节），没有新增平行订单权威。原开发文档中的生产待验状态属于当时证据；后续部署以独立发布记录为准，不据此扩大真实交易授权。


## 12. U0 统一同步底座（已合入）

原完整 backend、手动 API、北京时间 22:00 调度和 restricted 入口复用 [SyncExecutor](../backend/services/restricted_sync.py) → 原四券商 `sync_and_persist` → [PositionSnapshotRepository](../backend/services/broker_sync/repository.py) → 原 Upsert。未创建新调度器、任务队列或资产库。完整 backend 通过原 IBKR adapter 的只读 facade 取数，不更改其已授权交易开关；restricted 保留原严格只读进程前提。

`start_account_sync` 使用原私有 prepare 保护桥。MCP 启动环境须设置 `WEALTHPILOT_ACCOUNT_SYNC_ENABLED=1` 并具备 real/prepare 配置，Backend 须配置 `WEALTHPILOT_ENABLED_SYNC_BROKERS`。用户要求刷新、查询最新券商数据或核实新成交时，ChatGPT 可直接指定一家已启用券商或一个现有不透明账户引用，并生成和保留请求 ID。服务端核验账户归属。IBKR 沿用 `snowball` 存储标识，显式 `ibkr` 仅适用于已配置的 IBKR 账户。普通存量读取始终只读。

新请求在原 claim 事务内绑定 Run。一旦受理，同 ID 与同账户返回原 Run（含租约过期，过期从只读投影可见），跨范围返回冲突。busy 表示本请求未受理，返回并行 Run ID，accepted_at 为空。读取原并行 Run，不自动重试。启动结果未知时仅按原 request_id 查询。B2 成交覆盖验证必须有同账户事件与原 import 收据。旧 Run 缺新增查询时钟或 Run 到 import 的引用时保留 UNKNOWN。既有 22:00 调度不依赖此能力，不新增 Schema、调度或余额账本。


原 PositionSnapshotRun 在短事务内认领 Portfolio/broker/account/source，提交 token/300 秒租约后才外部 I/O。跨连接唯一索引限制同 owner 一个 running；发布重新锁库、重读 owner/token/租约，原子写快照、Position 与 success。过期旧 worker 不得覆盖新结果；崩溃 run 仅可在租约过期后由后续请求替换，旧 NULL context 必须人工核实。没有新增 queued/retry_wait 状态或后台持久重试扫描器。

异常空、部分读取失败、重复 canonical symbol/币种、owner 冲突或非零估值未知 FX 都拒绝发布并保留 last-good。Tiger 证券/现金须实际来源账户证据；SDK 3.5.8 合法纯现金用 gross_position_value=0 证明。原币现金与手工/导入/API 余额身份碰撞阻断，成功历史不能自动认领旧现金；已确认的同笔现金只允许显式 CAS 映射，见专项 Runbook。确证空仓须来源独立完成/覆盖证据；Tiger STK/FUND/CASH 与 Futu HK 仅声明支持分区，未覆盖旧持仓保留并标 partial。现金/持仓时间、价格时间与抓取时间分开，无法证明的时间为 NULL；run success 仅表示原子发布成功，不等于实时、全账户质量合格或成交覆盖。

[FXService](../app/fx_service.py) 是唯一汇率权威：latest TTL 300 秒，降级 TTL 15 秒；实际来源日期超过 4 个日历日为 stale，失败可复用带原日期的 last-good 或显式 hardcoded fallback。未知币种不再默认 1:1；非零未知 FX 保留账户 last-good，已确认零余额可存 0 但 FX rate 为 NULL/质量未知。CNH 保留独立币种；原 FrankfurterProvider 对涉及 CNH 的折算使用 Frankfurter v2 / Bank Indonesia 同日 USD 两腿报价，原 FXService 验证日期并记录 `provider_frankfurter_v2_BI_USD_cross`；缺腿/混日不使用另一条交叉路径绕过，其他币种仍用原 v1。U0本身未改变MCP权限；原七项读取工具不隐式刷新，后续U1显式prepare独立鉴权，U2/B2/B3只读扩展见第3节。

U0 只增加 run 的 context_json 和活动 owner 唯一索引；共享 SQLite 严格 digest 仍验证，显式迁移流程见 [U0 实现及发布输入](U0_IMPLEMENTATION.md)。U0 发布及 CNH 修复的生产验收由用户确认；本任务未重新访问生产。U1固定视图见第13节，U2已接通成交触发/覆盖核验（第14节）；不得从视图或Run成功推断成交已覆盖。


## 13. U1 固定资产视图（已交付）

[原 prepare 编排](../backend/services/asset_analysis.py) 复用 U0 SyncExecutor/账户 claim/Last-good。显式 prepare 由受保护 loopback Backend 接收；存量读取入口保持只读，prepare 为显式启用的非纯只读工具，不能以原只读权限暗中刷新。任务 ID 与 Portfolio 在原 WealthSnapshot 的 nullable 身份字段和 partial unique 索引约束，payload 保存不可变派生视图；原趋势观察排除分析行。

4.7 B-1 在原 Backend 调度中调用 [日状态服务](../backend/services/portfolio_history/daily_state.py)，复用已有固定 U1 或独立短命只读副本上的原 U1 事实提取。采集时点、北京时间日界、源有效及观察各自保留。独立短写入只追加 `portfolio_daily_asset_states`，原 U1、财富趋势和成交事实原样保留。状态缺口不推断无资金或零交易。

2027 年度例外沿原 00:10 调度，在同一次只读冻结上将完整 U1 与 2027-01-01 00:00 BJT 日界原子写入既有两表。年度 U1 与共享修订通过源字节 SHA-256 绑定；年度记录不挤占普通 U1 请求或进入实时调仓资格。被冻结的登记值、截止估算和未知金额分别保留。显式、精确来源支持的非投资订正追加共享修订，沿用已验证的原投资边界。超出自然采集窗口未成功留存时报告缺口，不以期后库存生成首版。

原财富固定投影通过可选 `annual_wealth` 同时提供观察总额、年度修订标识和有证登记小计，年度修订不改写冻结观察。年末普通登记时间采用历史无时区列，单次核查宿主当前时区不能反证每笔旧数据的生成时区。保留原时钟及未知。存在截止前发生、期后才收到的人民币原件时，原 `revise-annual` 可接收私有 `--reviewed-wealth-evidence` 与 `--source-document`，核对原件哈希、实际生效与观察时间、账户组合、具体登记项目与精确 U1。无原件、超截止、无金额身份匹配不修订。涉及投资资产时独立显式提供 `--investment-boundary` 并沿用原 B-2 库存及事实改进检查，不能由财富侧订正提升；后续财富侧订正据此保留当时的投资版本和资格。

4.7 A 的 [PeriodInputsV1](../backend/services/portfolio_history/period_inputs.py) 在调用方同一读事务内获取两端日状态、历史经济事件及六组来源覆盖。已存证券成交和 IBKR 换汇继续引用原 B2 证据。新增经济事实以 `period:v1:` 隔离收据及事件，旧 B2 在计数与证券分组前排除。历史账户未绑定、缺流水或内部转移缺对腿时，保留 UNKNOWN。账户分组齐全本身不证明资金流覆盖。 历史名单覆盖、边界净值、期间本金和归因有各自资格。边界补证带业务日、修订与原哈希。#100 可对原成功 Run 完整绑定的已登记 Spot 余额给出边界估值，仍保留原 PARTIAL，期间本金和历史账户范围另证。 普通日可用经复核的权威净值或界前最多四小时的已对账分项估算补证。证据附原日状态 Revision 与哈希，仍沿 HistoryImport 留痕。Binance Spot 以界前库存、报价与 FX 估值，前后官方余额仅用于核对连续性。已证单笔本金和报表通道范围独立留证。

同一 SQLite Backup 版本上的原 Portfolio/Wealth/reader 结果持久化；原 PEER/Skills 在限时、私有、hash 验证且只读的任务输入上运行，不改 decision_engine 或主 Backend 的全局 engine。Web/MCP 按 snapshot_id 读原 payload，不能查询当前表冒充旧 ID。账户同步、证券/行情、FX 和手工日期分列；缺失/过期则降级并取消精确调仓资格。Issuer 映射只合并已证实直接权益的 CNY 敞口，保留证券/数量/成本，不按币种/同名猜测。

权限、字段必要性、输入期限、状态/恢复和生产迁移边界见 [U1 实现说明](U1_IMPLEMENTATION.md)。U1没有新持仓库、财富算法或订单状态机；后续U2复用该视图合同。U1已生产交付，历史Schema部署步骤仍按原Runbook追溯，本次不执行迁移。

PR #24 修复：原 Run context 在原子发布时记录实际 Position 投影指纹；freshness 复用和冻结副本内均验证，不把最近 success 当当前行完整证明。无旧证据须刷新或降级，不事后认领历史事实。原 PEER 输出前重核同 ID 时效，Web 采用最终质量；最近失败尝试使用原安全错误白名单，与 last-good 质量分列。未新增 Schema。

4.4 A-min本地候选在原Portfolio/Wealth域增加[纯分母投影](../backend/services/investable_assets.py)：消费同一U1 payload的来源事实与内部scope evidence，返回原PolicyAssets及不可变来源hash；没有数据库/Provider读取、写入或新API。旧U1缺完整证据时仍UNKNOWN；不接入B2的PolicySession装配和目标差距。输入合同见[U1补充](U1_IMPLEMENTATION.md#44-a-min合格分母纯投影本地候选)。

4.4 B2候选由原Wealth Owner在U1冻结发布时读取私有用途/覆盖证据，保留原Portfolio全持仓范围及账户来源；原Allocation GET只读既有固定视图，复用A-min、PolicyAssets及请求级PolicySession计算ACTIVE五大类差距，来源不足409而非假零资产。原政策/组合页面显示证据与到期UNKNOWN；不含同步、穿透风险或交易。无共享DDL/政策写入；Owner文件与真实数据资格须另行确认，见[原U1合同](U1_IMPLEMENTATION.md#44-b2-owner凭据与active配置接线)。

4.4 B3沿原只读Allocation快照追加ACTIVE分层差距。原Wealth/U1、A-min及PolicySession共同约束分母、身份、时点和政策版本，原五类输出保留。一级、八个二级桶与有限ETF产品层按逐项证据汇总，未归类留在D并披露，不发布不完整分层的当前权重或金额差距。详见[B3合同](U1_IMPLEMENTATION.md#44-b3-active分层配置差距)。

政策结构化合同通过 PolicyReference 选择分母。旧版 `REGISTERED_NON_PENSION_ASSETS` 保留原语义。新版 `REGISTERED_LIQUID_INVESTABLE_ASSETS` 复用原资产投影，按注册账户身份、投资范围和用途证据纳入正资产，排除公积金与养老权益，单列负项。B3 分列增长、稳健、已知非战略预算及未分类金额，目标偏离使用完整分母。个人财富总表保留原口径。新版银行用途凭据沿用私有 Owner 文件中的既有处置证明，按单项登记身份附加绑定。在原有完整库存核验通过时可继承已核实凭据。余额、行情或其他库存变化不使绑定失效，资产身份、用途或限制改变则重新判断。

4.4 C 内核复用原发行人身份、U1/A-min 与固定 ACTIVE PolicySession，使用独立版本化 ETF 成分证据评估已知风险下限及有证上界。通过原 Allocation GET 和 Web 消费 B3 同源分类；MCP 风险读取与 PEER 组合复核可按已有冻结 ID 复用同一资格投影。详见[C 合同](U1_IMPLEMENTATION.md#44-c-发行人及-etf-穿透内核)。

## 14. U2 成交驱动同步与只读状态（已合入）

[OrderManager](../backend/services/action/order_manager.py) 是成交归并唯一 owner；原 OrderRecord 新增 nullable `fill_sync_json`，在原 pre-send claim 保存基线，在同一观察事务记录累计水位/execId 证据。原 [OrderPoller](../backend/services/action/order_poller.py) 在事务结束后调用 [SyncExecutor](../backend/services/restricted_sync.py) 的账户消费；原 [Repository](../backend/services/broker_sync/repository.py) 在 Run claim 下重读目标，同账户合并、持久退避/崩溃恢复、发布 fence 及覆盖进度一起提交。手动/22:00/分析前同步仍同一入口，发布也重核已跟踪覆盖。

[fill_sync 合同](../app/fill_sync.py) 只核对原交易前快照加已观察成交变化，不写预计持仓/现金，不提供交易状态机或收益计算。缺基线/原始券商持仓现金水位/实际成交时间、净零反向交易、未知实际费用/跨币种费用、现金延迟、execution 矛盾均保守未证实；同步抓取时间不替代源水位，当前 IBKR 原始持仓时间未知时不会宣称覆盖。实际成本继续由原券商同步发布，不能把数量对账当历史成本归因。IBKR 继续映射 snowball，同账户/Portfolio 绑定；Tiger 只消费已配置 Owner，Futu/国金不自动启用。

[原数据上的只读状态投影](../app/trade_status.py) 经 `/api/action/trade-and-sync-status` 和 MCP `get_trade_and_sync_status` 返回交易事实与同步/覆盖两种状态。新工具无 refresh/broker I/O，U2/B2/B3 的补充工具均保持只读；可选prepare不是纯读取，须独立鉴权。没有原账号、Token、anchor 或原始 SDK 回包。U1 冻结副本识别待覆盖进度，`FILL_SYNC_PENDING_OR_UNVERIFIED` 阻止未经说明的精确建议，旧视图不改。

原 OrderRecord JSON 中的有界刷新预算与覆盖证明分开：缺基线不会在首次缓存响应后停刷，永久缺证据也不会无限请求。已验证历史证明保留，后续 Run 派生 checkpoint 仅验证当前发布增量，不签认新目标；真实回退/冲突仍降级。细节由 U2 实现说明维护。

仅一列、零索引、零新表，显式 `--stage u2` 原迁移流程，Digest/receipt/停写/启写后不覆盖旧备份约束保留。设计、证据限制、测试及自然成交观察边界见 [U2 实现说明](U2_IMPLEMENTATION.md)。本轮不部署或进行真实交易。


## 15. 国金人工持仓权威与原生三文件历史来源

2026-12-19 [#293](https://github.com/song-buaa/WealthPilot/pull/293) 生产启用[人工管理服务](../backend/services/broker_sync/guojin/manual_management.py)。原账户通过用户确认维护持仓及实际经济事件，复用持仓/快照/期间事实和幂等回执；原市场行情与 FX 由 Backend 每日18:10 重估。人工权威生效后旧原生批次不可覆盖，旧 GUI 11:45/17:30 调度已停用。受控重估已验收，首次自然运行待回读。现金及收益资格仍按各自真实证据裁决。下述原生实现保留历史和恢复能力。

原GuojinSyncService/Adapter读取GB18030/TAB的stock.txt、hgt.xls、sgt.xls；沪/深港通同代码以通道限定身份保存，数量/成本不混合，人民币市值/成本/参考盈亏不再二次FX。旧MiniQMT退出，22:00不再拉国金，Tiger/IBKR等原任务不变。

国金默认三渠道，深港通有证停采后只取普通账户及沪港通；按当前数量计港股通持仓，具名零数量且零市值才视为已清，清除仅限同户当前投影。[原国金编排](../backend/services/broker_sync/guojin/daily_sync.py)复用Parallels current-user、Windows原生worker、私有profile/批次证据及原验证器，先候选验证再原子ready，再原SyncExecutor→Repository claim/fence→Snapshot/Upsert发布。按需与11:45/17:30共用同一CLI、flock/mutex及有限超时；历史 LaunchAgent `com.wealthpilot.guojin-native-twice-daily`曾加载、现已停用，原双窗口11:45–12:15、17:30–18:00分别保存完成收据，恢复上限15分钟。实际自然运行仍按收据观察，不以加载PASS替代。

金额精确PASS；差额同时≤独立总资产0.5%且≤2000元才WARNING允许，超限或身份/文件/来源失败仍阻断。不平账、不修改原金额。v2观察来源的券商查询/估值时间与完整性UNKNOWN，complete=false：仅更新已证实正持仓，缺失行不清仓、来源现金0不覆盖Last-good，不自动认领历史汇总/截图/导入。真实账户与旧行订正沿私有证据及原CAS规则；失败保留Last-good。运维入口、状态/日志及恢复见[原生同步](GUOJIN_NATIVE_SYNC.md#41生产运维现状2026-10-22)。原生实施未新增Schema或服务。

## 16. D1 资产质量（已合入）

发行主体仍由原 instruments.issuers 投影，补充有证据的美团/PDD；只聚合市值，账户/通道/证券数量及成本不合并。原 canonical classifier 复用有官方上市证据的 Tiger QQQ、LI、PDD 载体例外，未知基金不猜测。无新持仓、现金、分类系统或收益库。

原 U1 capture/public_view 在同一不可变输入上输出 A 战略配置、B 大致金额、C 精确参数及逐项阻断；原 can_propose_rebalance 对应 C。可选 analysis_scope 与原 symbol 限定用途/相关证券，贷款陈旧不阻断无关单标；养老金关联未证实继续人工核对。原 WealthService 仍负责主/副表与去重，编辑时间不再冒充余额有效日期。

来源查询/抓取/发布与持仓/现金/行情有效时间分离：Tiger 服务器资产更新时间仅用于现金，IBKR 本地账户读取时间不再填 source cash_as_of。原 market_hours 增加基于本地交易日历的估值评估，原交易触发判断不变。Web/MCP/PEER 共用质量 owner，输出时重新核同一视图；资格不替代任何 B0 交易门。零 Schema 变更，旧固定 payload 不改，详见 [D1 实现与生产验收边界](D1_IMPLEMENTATION.md)。

## 17. B2 历史成交与归因（已交付）

历史成交新增权威为原 Portfolio 域 [portfolio_history](../backend/services/portfolio_history)，仅存券商 execution/现金流及独立覆盖/来源证据；OrderRecord 仍是原订单权威，Position/Run 仍是持仓/现金权威，Wealth 统计不变。两张事实表不是持仓或余额账本，原均价不能反推历史。IBKR 库存同步通过原 Adapter 有界读取可见的近期逐笔成交，定时与按需共用原 Run。显式历史导入沿用原 FXService 和私有证据链；原 MCP 新增只读 get_trade_history，Web/PEER 读同一确定性结果，snapshot_id 沿原冻结数据库，旧视图不改。

覆盖权威沿原 evidence_json v2 的来源哈希/范围和独立期初事实，人工标记本身不授予完整资格；来源业务日、纯日期区间及共同计算截止合同见 [B2 定向修复](B2_IMPLEMENTATION.md#7-pr-29-定向修复后的覆盖日期与截止合同)。

系统移动加权成本、券商报表法及当前账面盈亏分开呈现；缺期初/连续覆盖/费用/分红/历史 FX 时相关计算保持未知。IBKR 原账户同步滚动补取有界 Activity Flex 报表。近期可核数量差额超出 Activity 覆盖时，可选 Trade Confirmation 同 Run 单日补证。两个来源分别保留原件及回执，共用原 B2 证据、去重和事务。全组合 TWR/MWR 与 Tiger/国金原生历史报表仍在范围外。Schema 是 2 表/2 显式唯一索引，复用原迁移 --stage b2 与严格 Digest；本轮不部署/补真实数据。合同、Gap、成本/收益条件、权限与生产回滚见 [B2 实现说明](B2_IMPLEMENTATION.md)。

## 18. B3 交易交互与只读产品查询（已交付）

原 ActionDraftCard/ConfirmOrderDialog 消费原link_handoff/ExecutionBatch及U2交易同步投影；最终人工操作仍由原confirm/version/hash/TTL/WhatIf/资金/OrderManager约束。新增只读恢复不取报价、不落库。产品证据归原 [instruments 域](../backend/services/instruments/tradability.py)及原Adapter；MCP薄适配复用U1固定loopback/token读取端点，未配置时只读已有身份。产品查询不调用prepare/sync/WhatIf或订单动作，不改变共享SQLite权限；缺账户权限证据UNKNOWN而非授予YES。详见 [B3](B3_IMPLEMENTATION.md)，没有新订单状态机、现金账本、Schema或服务。

国金最终上线合同：原解析器记录精确PASS/双上限估值WARNING/超限阻断；原生v2来源仅用真实观察动作排序，券商时间和完整性缺证据保留UNKNOWN。原Repository的默认关闭观察行选项仅供国金显式reconcile使用，不清仓/删除未观察到的行，不退役旧汇总；Run.complete=false供原U1质量判定。具体权限与政策以[原国金合同](GUOJIN_NATIVE_SYNC.md#最终上线政策估值-warning-与可观察来源当前合同)为准。

> 下列早期扩展保留原技术合同及阶段记录。现行入口与后续验收见 [Registry](CAPABILITY_REGISTRY.md#正式业务模块映射)。

## 4.2 开发扩展：分析证据资格

4.1 当前财务来源 V2 候选沿原 L1 证据工具接入。SEC 目录和 Submissions 锚定发行人及披露窗口后，原 AV 缓存优先提供可判明会计口径的结构化字段。缺口走 CompanyFacts，再按目标期间读取已声明原件。供应商观察单列在当前财务收据，原 Financial Research 通过显式当前模式计算。严格 PIT、旧 S3 冻结复算和投资政策仍使用原资格，详见[三级来源合同](V42_US_FINANCIAL_SOURCES.md#三级财务来源-v2)。

P1研究内容沿原Owner扩展：独立核验的旧季度进入历史比较分区，不改变当前字段时钟或交易资格；[纯财务研究投影](../backend/services/market_data/financial_research.py)复用原AV窗口/求和、原FXService和已验证技术价格，按完整起止期间/币种/会计及ADS口径生成变化和静态估值。原Output Policy以字段绑定插入数字，研究段落可讨论非执行性价格观察与退出条件，不能补造数字或发出即时下单指令。原ExitPlan的research_plan与执行价量字段分开：用户意图/历史参考仅为假设，日期优先于默认值；L2–L4公式、E1库及PR56运行机制不变。合同与UNKNOWN见[来源说明](V42_US_FINANCIAL_SOURCES.md#p1-专业研究扩展2026-10-29-开发中)。
P1.1仍在原纯投影内选择同原文比较列/明确精度相容值，保留不同披露原值和未解释差异；原表格修正列币种注记与EPS/股数分组，原Output Policy保留绑定数值并区分安全拒绝子原因，无新的来源或任务Owner。合同与生产待验收见[原记录](V42_IMPLEMENTATION.md#p11-多披露比较与数字解释2026-10-29-开发候选)。

原 PEER / invoke_skill 仍是唯一专业链路。新增内部证据Skill在原行情/Pattern收集后评估来源时效和冲突，再由原Expressing限制输出粒度。证据来源时钟与抓取时间分开；原行情Registry产生OHLCV，日/周观测与实际订单限价分开。L1方向、L2静态测算、L3精确建议、L4人工交易准备分别门控；4.2不授予L4或任何订单/同步权限。复用入口见[能力索引](CAPABILITY_REGISTRY.md#42-单标决策早期证据门槛与实现)，开发/验收记录见[4.2记录](V42_IMPLEMENTATION.md)。

4.2的[组合函数](../backend/services/position_analysis.py)连接原证据Skill、issuer、AllocationService和原研究事实投影，不新增资产/贷款/订单Owner。阶段目标复用本地配置真相源模式，[独立配置服务](../backend/services/stage_targets.py)维护候选/确认/期限/停用；仅服务端显式配置的当前有效记录可满足目标门槛，请求布尔或digest不可自证。正式纪律/默认参数保留原owner。候选尚未激活。

[自动退出候选](../backend/services/exit_candidates.py)只选择阶段和账户顺序，资金与分母由原simulate_exit_scenario计算；支持不同去向及其他退出后的被动集中比较。原Expressing单次调用保留引用型专业推论，全部数值仍由程序提供。单标、多标、组合、MCP与Explain最终统一门控；L4关闭，D1 false不可升级，缺单位/费用不猜股数。原AV扩展FCF与字段级时钟，缺源降级。

[Web固定快照适配](../backend/services/snapshot_chat.py)以一次性子进程复用U1 frozen_input和既有MCP只读数据库边界，在同一冻结库执行原PEER；不在共享Web进程改绑数据库，不启动后端lifespan。返回后复核资产、贷款、目标、原证据和单位/费用时效，只保存/返回安全投影；会话沿用原conversation服务。无快照仍走原入口，无新增模型引擎、Schema或依赖。工程与真实业务验收边界见[4.2记录](V42_IMPLEMENTATION.md)。


4.2 首轮真实投研修复沿原 Owner：AV adapter 的三个端点独立分类/缓存，逐端点抓取时间只作抓取时钟；四季度现金流可独立读取，连续零 CapEx 不产生可信 FCF。原研究 Facts 的可选 `financial_observations`（`source_field/value/currency/fiscal_period_end/period_basis/rounding_unit`）只读传递给证据 Owner，与同期间同币种 AV 原始季度观察比较，不以叙事 KPI 或文本猜测替换财报。冲突双方保留，L3 被阻断。

行情入口复用 [symbol](../backend/utils/symbol.py) 的持仓市场投影，优先 stored canonical symbol，保留账户渠道与估值币种；原 Registry/缺失交易日校验不变。专业解释新增 `technical_trend` 定性主题，只由有效技术证据支持；旧解析失败时只恢复同次模型的解释候选，再由原 policy 重核。`explanationDiagnostics` 只含阶段、数量、分类原因；原文和私人资产上下文不进入诊断。旧 Reviewer 的 reasoning/risk 空字段不再作为新合同的缺解释证据，真实候选缺失仍明确失败；所有最终输出门与交易边界不变。详见[修复记录](V42_IMPLEMENTATION.md#首轮真实投研验收修复2026-10-23)。


2026-10-27 L1证据链开发候选仍复用原AV/Research/证据/输出Owner：配置每次解析且不隐式跨账户轮换；财务来源冲突按字段传播，真实盈利/现金流背离保留为风险事实；原事实层仅在服务端独立原文核验 owner 确认后可关联逐季度官方披露；研究卡自报字段不能认证来源，当前无该 owner 接入时保持 UNKNOWN，保留双来源出处，不以公告/抓取时间改写财期。技术L1可引用独立合格周期，原technical_verified保留完整日周含义；Web/Explain重核周期，L3完整门槛不变。新闻抓取与入库时钟分开，既有卡有界优选。无Schema/交易/同步/模型变更，合同与生产待核对项见[实施记录](V42_IMPLEMENTATION.md#l1证据链p0p1修复2026-10-27开发候选)。

正常 MCP 分析的安全阶段诊断沿原 [server/BusinessClient](../pocs/chatgpt_skills/server.py) → [Worker](../pocs/chatgpt_skills/worker.py) → 原 PEER → IPC/Pydantic 返回，复用匿名 analysis_run_id 与原只读事件入口，区分协议错误与业务 ok/partial/unavailable。安全枚举投影和阶段记录不参与业务资格，不输出原文；未观测的模型/Provider 请求数 UNKNOWN。240/270 秒超时与专项预算 owner 不变；字段、离线覆盖及待授权的一次 LI 验证见[4.2记录](V42_IMPLEMENTATION.md#正常-mcp-单标错误诊断2026-10-27待合并候选)。

正常单标长研究在原[MCP server](../pocs/chatgpt_skills/server.py)提供start/get薄适配；[PositionJobs](../pocs/chatgpt_skills/position_jobs.py)拥有L1准入和持久收据，原Worker/PEER仍是研究与证据owner。后台BusinessClient与HTTP生命周期解耦；get只读工件。原进程锁与跨进程文件锁协调单项L1，请求摘要和参数指纹在启动前提交。完整Evidence/ACTIVE过滤结果先原子保存、校验，再标completed；v2 Job返回analysis-report.v1和完整analysis.v1工件的哈希/字节数，不暴露路径。重启可恢复完整结果，中断/过期收据不自动重跑。目录、配额、保留期必须显式配置，无生产默认保存或清理策略。同步入口不作自动回退；S3继续使用此Owner内保留的原进程内登记，其标准/专业入口和冻结格式不变。详见[持久交付合同](V42_IMPLEMENTATION.md#l1-异步结果持久交付方案-c2026-11-05开发候选)。

2026-11-06 L1 Expressing 开发候选：服务端 `analysis_only + single_position_research` 进入原Expressing的共用专业研究合同，持仓/未持仓均复用原Evidence、数字绑定、Reviewing及ACTIVE最终过滤。原[有界投影](../backend/services/market_data/l1_context.py)保留最新四季核心财务、当前/可比期、计算依赖和主题证据；软目标触发可逆字段名去重，不拥有财务计算或资格；原完整Evidence不裁剪。Sol Medium显式总输出32768，输入参考编码预检约40000上限，必要闭包超限不发送。无词表时使用保守UTF-8字节上界，不在研究中下载资源。facts-only默认正文精简，完整原事实仍存私有工件；PR96存储/幂等合同不变。开发冻结测量、真实调用待授权及来源边界见[实施说明](V42_IMPLEMENTATION.md#l1-expressing-有界上下文与输出预算2026-11-06开发候选)。

> 下列 E1 与 A–F 的编号和阶段标题沿用原专项记录。单标研究及复核由 4.2 消费，组合治理 E/F 归 4.5。

## 4.3 开发边界：E1 研究记录



E1-B0/B1/B2/B3均属WealthPilot 4.3内部阶段。B1独立分支新增 [轻量研究域](../backend/services/investment_thesis/service.py) 和显式私人SQLite，保存不可覆盖假设/证据/复核，不复制Position/账户/订单账本，也不修改业务库schema。专业分析仍为原PEER/AnalysisRequest/AnalysisResult；原MCP任务内存不是E1永久档案。

CLI为显式研究写入口；[可选MCP](../pocs/chatgpt_skills/investment_thesis.py)按固定scope查询私人研究库。B3-1经显式E1私人库与写开关启用 [研究预览/确认桥接](../backend/services/investment_thesis/bridge.py)，仅写原E1研究表；E1-I1已完成私人ChatGPT真人保存及重启读回验收。原业务库/资产/交易权限不变，每条研究记录仍须先预览再由用户当次确认。资产/FX/发行人/已核目标继续原owner；加仓敞口函数纯计算，缺证未知、无ETF穿透，不同步或交易。

S5 日常消费在已配置 E1 的 MCP 会话中按意图发现，由客户端按明确证券身份读取原 Thesis 和 Review，并与当前合格证据对照。单标由 4.2 解释企业判断变化，组合按需要由 4.5 消费。PEER 仍沿原研究路径，历史判断只作带归属的上下文。行情、普通仓位偏差及纯数学模拟沿原轻量入口。见[消费 SOP 与验收](v4.3/E1_B31_RESEARCH_SAVE.md#s5-日常消费与验收42)。

B3-2沿同一私人E1库显式迁移 [监控事件及待办收据](../backend/services/investment_thesis/monitoring.py)，原Thesis/Review表及不可覆盖触发器不变。监控必须绑定当前Thesis revision和已完成Review的`next_review_at`/`next_review_event`；确定性事件键去重，版本推进、取消、关闭、未来/身份不明事件拒绝触发。扫描只读研究记录并追加监控收据，不运行PEER、Provider、账户刷新或订单。现有backend APScheduler未接线，生产持续任务为OFF；ChatGPT Scheduled task 已通过私人只读工具完成 TEST ONLY 提醒，但不改变 WealthPilot 自建通知 `NOT_WIRED`。B1历史见 [4.3 E1记录](v4.3/E1_B1_IMPLEMENTATION.md)，保存责任见 [B3-1](v4.3/E1_B31_RESEARCH_SAVE.md)，监控边界见 [B3-2](v4.3/E1_B32_REVIEW_MONITORING.md)。

N1不新增schema或scheduler：[自然扫描](../backend/services/investment_thesis/natural_scan.py)只对显式opt-in的US证券复用原SEC directory/Submissions/full-submission读取，首次建水位不回放，后续用CIK/accession/接受时间/原件哈希确定性去重；源失败追加失败收据并隔离，不能解释为无事件。[MCP适配](../pocs/chatgpt_skills/investment_thesis.py)新增第三项E1只读待办投影，使用稳定event key的at-least-once语义，不改变任务或研究记录。生产自动扫描继续OFF；Scheduled task私人连接和用户TEST ONLY提醒已通过。真实SEC验收发现抓取完成时间被误作PIT截止，PR59只以SEC acceptance/known clock判断未来信息并保留真实`fetched_at`。2026-10-29本对话已核对生产收据：4e4fdb4ea0831eb079cf96518f91d4397e326e05运行，18工具/E1 v2及既有canonical记录不变，4次SEC HTTP200，首次76 accession，独立进程0新待办，临时monitor取消。水位后真实新accession尚未验证；状态为E1_CORE_RELEASED_N1_NOTIFICATION_PASS_NATURAL_NEW_EVENT_PENDING，不是E1_RELEASED。上述扫描OFF/通知NOT_WIRED为该次验收值，今日状态本轮未重测。旧N1记录的修复待发布段落保留其历史时点，当前证据边界见[统一映射](v4.3/UNIFIED_INVESTMENT_DECISION_ARCHITECTURE.md#7-生产证据与现状差异)。实现、限制和一次性上线验收见 [N1记录](v4.3/E1_N1_NATURAL_REVIEW.md)。

P2汽车经营研究候选复用既有SEC原始申报来源Owner：只有经过原发行主体/CIK、accession、附件声明、正式发布与抓取时钟及原文哈希验证的季度经营观察值，才由Evidence Registry投影为L1可引用字段。EX-99.1附件声明可位于官方封面同一表格行的独立单元格，仍要求精确文件名与唯一链接。financial_research复用统一计算记录与原引用合同计算汽车交付、汽车销售收入、车辆业务毛利率及汽车收入/交付量近似值；Output Policy继续最终数字绑定。该行业层不修改基础财报、资产/交易Owner、分析资格或PEER编排；缺失独立季度/币种/业务口径继续UNKNOWN。XPEV完整原文已通过离线资格链，生产自动发现和真实PEER解释仍待验收。

PR-A估值必要输入仍归原Financial Research Owner：`build_valuation_inputs`消费Evidence的正式质量字段，显式报告币与时点，区分加权股数、点时披露股数、ADS关系和当前经济股本资格。部分借款现金差额不得用作完整净现金或权益估值桥；旧S3适用性不变。无新存储/Provider/Agent，详见V42实现记录PR-A。

PR-B候选沿原S3 `quality_valuation` 增加外国发行人ADS正盈利条件情景投影，原 `financial_research` 仍负责财务、价格和FX资格。普通长期研究请求经原 `position_analysis` 意图入口触发证据限定的参考敏感性；缺少合格价格、EPS、FX、上市单位或独立未来假设时保留N/A和反向条件变量。该投影不改变S3 domestic适用范围、PEER编排、ACTIVE政策或交易权限；缺少LI股本/完整净现金等必要输入时，恢复估值继续N/A。

S3 META权益资格候选沿原[method_applicability](../backend/services/market_data/method_applicability.py)及[pool](../backend/services/s3_pool_research.py)复用P2.1已核验SEC notice，仅拒绝未桥接资本结构的五年回报，保留质量卡，不启用P2盈利模型。规则/公开原件随原归档冻结，未知/损坏不放行；源码、时钟、历史兼容及验收边界见[S3说明](v4.3/S3_A_IMPLEMENTATION.md#meta-已知资本结构资格修复2026-11-03-候选)。

### S3专业研究方法选择（P3候选）

原MCP公司池的`request.method`向后兼容：默认`standard`复用原P1，`professional`沿同一PEER/Skill入口调用原P2.2经营模型。服务端版本化档案仅保存已评审研究假设，不成为财务或投资政策Owner；原SEC/Price/Evidence先资格化新采集，专业薄适配再核当前窗口、最新申报及研究上下文适用性，变化则逐公司UNKNOWN。META原权益门禁不因方法切换而解除。原归档保存完整父资格与参数/方法/来源，读回按冻结原Owner投影重算、无新网络/事实资格；漂移要求原版本，不静默改历史。无新MCP工具、Agent Runtime、数据库或交易权限；接口、年度原件快照复用与发布/验收边界见[P3合同](v4.3/S3_P2_OPERATING_RESEARCH.md#p3-专业研究产品接线候选)。

## L1质量样本与评测（开发候选）

研究执行及不可变完整原件继续归PositionJobs/PositionStore；Research Evaluation仅拥有受限原请求、原件引用、报告版本与追加评分/反馈，存于同一私有边界的独立有界文件目录。MCP复用原访问控制；native/Reader/client draft/human-reported final分开留证。不持有资产、E1、政策或交易权威，不修改公开Job/report版本。容量满仅停归档，不停研究。[数据/权限/发布合同](L1_RESEARCH_EVALUATION.md)。

## 4.4 D 多阶段模拟（候选）

D 读取同一 Portfolio 下既有 U1 快照，验证 U1 内容摘要和现役 ACTIVE Policy Bundle 摘要。每条路径从同一冻结基准复制计算。请求稿和本次评估各有独立摘要，评估摘要绑定评价时点和 ETF 证据。结果只存在于请求内存。四个动作可顺序组合出卖入现金、换仓、跨账户到账、偿债和失败路径。客户端声明属于假设，不能签发 Owner 证据。

| 合同 | 含义 |
| --- | --- |
| `paths.A`、`paths.B` | 独立的有序阶段，每个阶段有一个或多个动作；`B` 可省略 |
| `amount`、`fee` | 原币主单位的十进制字符串；售出费从收到的现金扣除，其他费用与支出之和不得超可用现金 |
| `cash_ref` | U1 的 `position:<id>`、据实排除的还贷储备 `wealth:<id>`，或前序动作生成的 `action:<id>` |
| `destination_per_source` | 目标币每一单位原币的到账假设，与冻结估值 FX 分开；在途留在单一资金批次，下一阶段可对该批次显式假设到账 |
| `external_cashflow` | `SALARY_CASHFLOW_REPAY`，只减少指定贷款；工资结余独立于投资分母 |
| `scenario_policy_hits` | 合格冻结基准的反事实越线。正式 `policy_hits` 保持空。真实分母 UNKNOWN 时仅给条件性金额及明确假设的研究比例 |

D 保留买入失败或未结算现金原有归属。跨账户转移限冻结 Portfolio 账户。卖出可用 `UNSETTLED`，再用 `TRANSFER_CASH / APPLIED` 对原账户、原币种的完整净资金批次假设交收，汇率为 1，费用为 0。跨账户可先用 `IN_FLIGHT`，再针对该在途批次向指定目的账户声明 `APPLIED` 到账，最后用到账动作的 `action:<id>` 买入。未交收、在途或未知资金不能直接买入；每次假设交收和到账都不代表实际可用资金。

当前登记组合可用发行人公开身份模拟新买入美元上市黄金信托 GLDM。该模拟头寸进入黄金预算，原真实持仓的分类、Policy 和交易权限沿用既有证据。未验证标的、币种不支持、资金归属未证、结局不支持和现金不足提供不同诊断。假设买入股票 ETF 增加可得的观察性敞口，新头寸缺独立估值时不会提升正式 ETF 下限。未知尾部不赋零。净资产仅在总体财富有据时计算。临界净偿债额依赖敞口、估值、费用和其他资金流不变。

Web 现有政策工作台复用同一只读模拟入口，支持编辑阶段输入及 A/B 并排显示。MCP 私有 Worker 与原 PEER 工具委托 AllocationService；无需新 U1、同步、模型或交易。A3 后使用真实 Owner/U1 和 ACTIVE 绑定验收，并继续保留隔离的合成 S0—S3 金样。

## 4.4 E 组合人工治理（隔离候选）

组合决定由原 E1 私有 SQLite Owner 管理，与单标 Thesis/Review 分开。显式迁移只新增组合决策历史和风险事件历史表、索引及追加保护。现有运行进程保持默认关闭，未改变单标 E1 的开关。候选要求私有库、独立 `WEALTHPILOT_E1_PORTFOLIO_MODE=ISOLATED` 和隔离发布或合成 ACTIVE Policy。部署和生产迁移需要独立批准。

- Web 在 Allocation 工作台预览 D 路径和组合处置。MCP 用独立只读预览和明确确认工具，PEER 工具只读消费同一历史/待办模型。无读取时写入或巡检任务。
- B/C 的当前正式事实触发组合风险候选，D 模拟命中、ETF 观察和 UNKNOWN 分开。持续事件按组合、规则及主体去重，互补一级节点只产生一个候选；风险解除需要正式、同范围的清除证据。到期与监控保留原风险证据的快照和政策溯源。日程由人工设定，政策交易日 SLA 目前无类型化运行时合同。
- 同一预览的分项独立选择，一次确认事务写入不可变版本及选中事件。重试需原令牌、指纹及同一选择；撤销追加新版本并退出原方案待办，风险事件继续独立追踪。正式例外只保存待定状态。
- 冻结实际 U1 内容、结构化政策、B/C 依据、D 规范输入和结果、正式/观察 ETF 版本及计算源码摘要。历史读取不重新计算。原核可实现不可用时仍可读当时结果；本切片未提供跨版本回放执行器。
- F 可读稳定组合决策/版本引用、原快照、原政策、场景、检查点、复核日和证据要求。检查点中的规范身份、计划余额、预算差距、假设和资金状态用于未来复核，当前不生成交易股数或实际执行事实。

隔离迁移使用 `python -m backend.services.investment_thesis.cli --store <isolated-e1.sqlite> --portfolio-id <id> migrate-portfolio-isolated`，仅对已初始化 E1 库运行。先使用 SQLite Backup API 保留一致副本。隔离回归验证旧 Thesis 版本未变、同一事务写入、不可变历史及备份读回。关闭组合开关即可停用新入口，既有 E1 继续读取原表；有写入后恢复应由 Owner 对照备份、版本和完整性另行批准。

## 4.4 F 组合实际复核（隔离候选）

F 只读原 E1 当前确认版或指定历史 revision，核对原 U1 摘要，并消费用户选择的既有较新 U1。默认选择最近确认、有阶段检查点且尚未撤销的方案。已撤销和被替代版本仍可读取历史，不能返回为现役计划。政策变更、到期和当前证据不足会保留原计划并要求人工审议。

- 原账户归属、规范证券、原币现金及 Wealth 负债用于快照差分。重复或不完整账户、未发布/已失败同步、陈旧来源、公司行为或无法比较的证券身份显示未知。价格和 FX 变化、跨户可能转移与执行归因分列。
- 检查点列出计划金额或本金、当前事实、剩余差额及质量。E 只提供金额目标时 F 不推算股数目标。实际证券数量只来自 U1。现金差额不证明到账，负债本金下降不证明资金来源。
- 执行证据复用原 Trade History、OrderRecord 及 Trade/Sync 查询。可显式绑定计划动作与已存订单 ID，只有同组合、账户、券商、证券、方向、时段和计划金额一致的原始成交证据才能确认对应交易。成交和持仓同步单独呈现。MVP 不自动匹配转账与还贷；缺独立 Owner 证据时保持待证。
- 当前分母、B3 差距和 C 风险沿用原解析。正式新增/持续/有证可解除风险与观察估计分开。只读复核不会更改 E 风险/历史或批准下一腿。续办沿用 E 的预览及确认。
- Web `POST /api/allocation/governance/reconcile`、MCP 与 PEER 继续使用原隔离组合治理入口，依赖未变。下一次复核时间由用户人工确定。无额外迁移、后台扫描、券商入口或生产启用。

## 4.5 周度投资管理

[周度归档与 MCP 合同](WEEKLY_INVESTMENT.md)采用固定组合绑定的私有 Markdown 与元数据。原 MCP Server 仅条件注册三项工具；继续使用 A–F、ACTIVE Policy 与其他领域的权威数据。历史复盘属于辅助经验，不能产生交易、账户同步、付费研究或政策变更。确认、修订、文件校验及备份恢复均独立于原 E1、E/F 和研究 Worker。

## 4.5 当前资产组合分析与复核

A/B/C/D/E/F 共用原 Allocation 当前一致性读取及 ACTIVE 的登记非养老资产口径。省略历史引用时，读取已入库的券商和手工资产，使用现有行情及日汇率。原临时 SQLite 副本服务单次计算，C/D/E 预览和 F 读取均不要求 prepare、写入 U1 或刷新券商。

- B3 的部分分类统计保留合格分母和未分类金额。受影响的桶、核心股及 ETF 产品用已识别金额和边界字段披露，原精确字段留空。独立闭合的指标继续输出精确统计；正式 5pp 复核沿用整体资格门。
- C 使用 `get_investment_policy_context(scope="risk")`。显式 `snapshot_id` 仍选择历史 U1。正式分母及该发行人的直接持仓身份、账户与估值合格时，可依据 `formal_lower_bound_pct` 触发 ACTIVE 规则，即使无关证据尚未闭合。该下限不证明安全上界。签名 ETF 观察结果列明实际持有的直接发行人及股票 ETF、可得间接估计和未确认关系，估计值独立于正式风险判定。
- D 使用 `simulate_portfolio_transition(request={"paths": …})`。同一请求的所有路径和阶段共享资产、汇率、政策及 ETF 证据。ETF 观察用同一冻结披露权重和各阶段持仓重算，比例标注明确的分母口径。当前结果的 `analysis_ref` 由服务端写入摘要绑定的私有分析缓存，五分钟内且仍存在时可供 E 引用。旧历史模式仍要求完整的 ID、快照 SHA 和政策 Bundle SHA；引用缺失或错误时拒绝。
- D 当前模式对已匹配、完整的最近成功入库持仓提供条件性卖出研究。动作披露持仓及估值时点，卖出款与后续结算属于情景假设。期初现金可用性、资金范围、FX、金额守恒和执行权限仍按原规则判定。
- E 使用 `preview_portfolio_review_decision` 直接预览当前资产，或以 `analysis_ref` + `selected_path` 复用 D。服务端校验组合、摘要及有效期；只在当前事实等价时接受 D 已审阅结果。报价取回时间与捕获时钟变化可通过，持仓、价格观察时点、FX、政策或有效风险证据变化需要重审。私有 Web 确认复核事实后，把原预览内容写入既有 `evidence_archive`。生产 MCP 继续仅可读或预览。
- F 使用 `get_portfolio_review_followups(reconciliation={})` 读取最近未撤销决定并与当前资产比较，也支持指定历史决定和显式历史对照。没有决定时返回 `NO_REVIEW_OBJECT`。市值、现金及负债差异不构成成交或资金执行凭证。

Web 与 MCP worker 沿用同一用户的原私有分析缓存目录。缓存丢失、淘汰或过期时重新模拟；正式历史由 E1 归档独立提供。无新表、工具或迁移。真实资产联合验收及正式保存分别受既有发布与用户授权约束。

## 4.4 E/F 最小生产启用合同

默认关闭。正式环境配置 `WEALTHPILOT_E1_PORTFOLIO_MODE=PRODUCTION`、`WEALTHPILOT_E1_PORTFOLIO_ACCESS=READ|PREVIEW|CONFIRM`。三档依次允许读历史/风险候选/复核、增加无落盘预览、增加明确确认保存。Public Demo 和未配置的进程不开放生产合同。`ISOLATED` 沿用原隔离入口。

- Web 沿现有私有回环访问保护。授权发布时在现有私有 `web.json` 加入 `"e1_portfolio":{"store":"<已存在的E1库绝对路径>","access":"READ"}`，按已批准的档位递进。Web runner 绑定现有共库、scope、Policy 和 SQLite 契约。确认写入仅在此私有 Web 入口，同源 POST 使用原预览令牌、指纹、选项及明确确认。MCP 沿既有私有真实配置、同一 SQLite 契约与 E1 路径设置上述变量，提供读取及按权限预览。生产 MCP 预览提示到 Web 重新预览并确认。PEER 可读同一复核结果，沿原宿主的访问边界。
- 现有 U1 由服务器按快照 ID、SHA 和 Portfolio scope 读取。生产拒绝合成快照或隔离版 Policy。当前正式 ACTIVE Bundle 原样复用。资产资格不足保留 UNKNOWN，观察与执行证据仍分层。
- 授权维护窗口先停止 E1 客户端，使用现有 Python 显式运行以下命令。它验证原 E1、通过原 SQLite Backup API 创建并验证新备份，在原库单一事务新增组合表及保护，检查 FK。不迁移业务库，不在服务启动时迁移。

```sh
"$EXISTING_PYTHON" -m backend.services.investment_thesis.cli --store "$E1_DB" \
  --portfolio-id "$PORTFOLIO_ID" migrate-portfolio-production \
  --backup "$NEW_PRIVATE_E1_BACKUP" --services-stopped
```

统一发布先验收关闭态。启用 READ 后对照同一现存 U1、ACTIVE PolicyReference、旧单标 Thesis/Review 和 Web/MCP/PEER，确认 UNKNOWN 及历史一致。随后按发布授权开放预览与私有 Web 确认。确认真实写入需有独立的用户实际选择。故障时优先撤回配置，新增表可留存。若需恢复库，按原 [SQLite 快照备份恢复](../pocs/poc03_mac_mini/snapshot.py) 停止客户端、校验备份及保留当前库，再恢复；恢复后按 E1 原 Owner 权限设 0600。恢复前核对备份后产生的记录，避免遗失真实决定。

S3 4.5 policy-scoped company research uses the read-only ACTIVE Policy Owner and the existing Company Pool Worker. The price revaluation child references the prior professional artifact and preserves its terminal date. See the [Phase 1 contract](v4.3/S3_RELATIVE_VALUE_CAPITAL_ALLOCATION.md).

### 公开行情与资产分类边界

S3 Phase 2 的实时采集按 ACTIVE 范围向原常规行情 Worker 请求一次公开报价。内部通道仅接受标的列表，不能选择其他业务操作。配置和认证留在原 Worker。报价回执按真实来源、日期精度和获取时钟冻结。旧研究方法文件不变。

IBKR 持仓分类在原 instrument 目录核对合约与发行人双重身份、上市地、原币和产品类型。当前库存投影可重核原未验证的 API 持仓，保持历史固定视图、登记金额、分母和风险证据门禁不变。

### 手工资产金额维护 V1

4.1 在原 WealthService 旁提供 [手工金额事务](../backend/services/manual_wealth.py)。4.0 仅在私有连接配置独立桥后注册两个工具。当前读取由原只读 Worker 检查维护资格和行版本。固定视图保持冻结。Backend 复用本机桥，单进程内暂存不可变预览，重启丢弃未提交预览。仅允许原组合可核实的手工资产。养老基金须有养老登记，银行须核对原登记身份。余额来源与登记来源分开，商业养老险按累计实缴保费维护，资产用途和原统计门不变。

提交在 BEGIN IMMEDIATE 内先查原回执，再复核身份、重复关联、行版本与冻结 FX。只更新原币余额、人民币折算、余额日期与核验和写入时钟，原 WealthItemSnapshot 逐项追加人民币值。既有快照不变，不触发 Web 聚合、账户同步、收益事件或交易。原快照没有组合内唯一的操作标识，故由显式迁移增加 manual_wealth_receipts，以组合与令牌摘要防重，同时保留变更、确认摘要、历史引用和写后读回。该表不参与资产计值。客户端确认约束见[能力索引](CAPABILITY_REGISTRY.md)。

### Mini 生产共享库切换

原受限部署器保持唯一生产入口。复杂发布通过同一切换锁调用 [共享库发布编排](../pocs/poc03_mac_mini/shared_release.py)，正式迁移由原 B0 工具以服务用户执行。root 仅管理固定服务、发布锁和安装权限。发布覆盖与恢复见 [Mini 发布说明](../pocs/poc03_mac_mini/README.md#v2-受限生产发布覆盖)。

### 汇丰香港通知与月结单

独立汇丰轮询复用现有 Backend 调度器、只读 Gmail OAuth 和消费锁，启用键为原私有 hsbc_source 中的 poll_minutes，允许 5 至 60 分钟。未启用时保留原 09:00 通知路径。启用后独立任务窄查两种通知，消费全量仍在 09:00。按两天重叠查询、成功水位、失败退避及原证据哈希去重。查询未完成时不推进水位。资金证据继续使用原资金事件入口。

汇丰 One 英版现金结单通过原件校验、独立预览和用户当次确认建立基线。保存原始 PDF 于现有银行证据目录，基线和批次幂等沿用 manual_wealth_receipts 的 hsbc-statement 命名空间。wealth:7 仍是唯一资产记录，原身份摘要不变。当前读投影逐币种换算，区分活期和定存本金，不把银行的港币等值总额写成港币可用余额。原 FX 缺证时显示最近一次确认回执及质量限制。余额基线未确认前，通知只链接已有事件，普通手工维护继续有效。

结单日及此前同日通知不重复叠加。晚到通知可在读取时重放，观察时间、结单日期和实际交易时点分别保留。余额参考值不赋予完整资金流或正式收益资格。结单未知流水类型不推定为收益或本金。Portfolio+ 投资结单不走现金资产入口。

### 年界补证与双日报待审修订（#227、#335）

投资和财富沿同一个年度证据，养老后补的来源、有效日和后验观察时点由原年度修订服务绑定。HTML 审阅输入逐版核对原 U1、B1 及投资锚指纹，只有同一投资事实的财富补证可以沿原生钱包封签。首份冻结观察、自然日报及资产历史均保留。独立养老补登不进核心、投资、期间损益或外部流；观察增减和经济流量分列。

普通可投资口径沿登记流动资产合同。正式策略资格仍由原投影独占。年度财富报告在原政策绑定和有据六户勾稽后可另列条件参考：原发布证券及现金逐行对照、原币价格和冻结汇率、钱包底层仅一次、登记银行分量。排除公积金及独立养老，不以可用余额重复加现金。钱包仅在登记范围完整、同次原生零证明与已退出产品同时一致时去除串行发布投影的过时余额，保留历史快照。条件列不放宽正式分母和收益。

投资账户近似和财富同窗只消费原有来源。经确认的现金管理近似不回推本金。已登记账户的两端余额、单一事实和适用条件需要同时满足才能作条件行，组合与账户的资格分列。财富观察差、资金通知、去重后已核实际事件、条件收益分列；不得用余额校准倒推流量、收入或收益。版本提交走原报告工作流，仅新建待审版。

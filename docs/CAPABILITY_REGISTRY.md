# WealthPilot 已有能力索引

## 正式业务模块映射

业务归属使用[正式 4.0—4.11 模块编号](ARCHITECTURE_CURRENT.md#4x-正式产品模块)。编号标识消费场景或牵头职责。技术 Owner 和入口仍以各条记录为准。代码实现、生产启用与真实业务验收分别记录；带日期的早期候选、环境和数量保留为历史证据。

| 业务模块 | 代表能力与原复用入口 | 已核状态与边界 |
| --- | --- | --- |
| 4.0 MCP 架构 | [Server](../pocs/chatgpt_skills/server.py)、[Worker](../pocs/chatgpt_skills/worker.py)、[MCP 工具清单](#mcp-工具清单) | 生产注册和 ChatGPT 工具发现分别验收。具体工具继承原权限与启用条件。 |
| 4.1 Data Center | [PortfolioService](../backend/services/portfolio_service.py)、[U1](../app/asset_views.py)、[QuoteService](../backend/services/market_data/quote_service.py)、[Evidence](../backend/services/market_data/evidence.py) | 复用已交付读取、来源与冻结视图。证据覆盖、时效、历史资格及正式分母分别判定。 |
| 4.2 单标决策 | [PEER](../backend/services/decision_service_v3.py)、[证据 Skill](../skills/wp-assess-position-evidence/SKILL.md)、[PositionJobs](../pocs/chatgpt_skills/position_jobs.py)、[L1 质量评测](#l1-研究质量评测v10) | L1 v2 已接入生产；报告、数据及评测覆盖按各结果资格留证。 |
| 4.3 资产配置 | [Policy Runtime](../backend/services/investment_policy/runtime.py)、[Policy Fast Release](v4.3/POLICY_FAST_RELEASE_P1.md)、[政策消费者](../backend/services/investment_policy/consumers.py) | ACTIVE Policy v4 已有生产读回；审批、签发、激活及历史回滚沿原合同。 |
| 4.4 量化策略 | [S3 入口](../backend/services/s3_research_entry.py)、[S3 Skill](../skills/wp-compare-quality-valuation/SKILL.md)、[离线回测](../research_backtest/__init__.py)、[签发方法校验](../backend/services/investment_policy/execution_timing.py) | S3 v1.1 已通过限定范围生产读回。签发方法 v1.1 已上线，真实市场证据资格仍 PARTIAL。策略研究保留原交易边界。 |
| 4.5 组合评估 | [AllocationService](../backend/services/allocation_service.py)、[场景内核](../backend/services/allocation_scenarios.py)、[E/F 实现](../backend/services/investment_thesis/portfolio.py) | A–F 已有上线证据；一般组合读取与正式精确分母、正式风险及执行资格分别判定。 |
| 4.6 IPO 申购 | 复用 Data Center 的发行证据、合约身份及账户资格 | 暂缓。以实际有证入口判断可用范围。 |
| 4.7 收益分析 | [期间计算服务](../backend/services/portfolio_history/period_performance.py)、[原当前表现](../decision_engine/llm_engine.py)、[Portfolio 历史域](../backend/services/portfolio_history) | C 包提供确定性期间金额、Modified Dietz 和四维贡献；依赖 4.1 的历史资产与经济事件覆盖。生产接入和真实六来源验收独立确认。 |
| 4.8 消费分析 | [消费 API](../backend/api/consumption_mcp.py)、[Analytics](../backend/services/consumption/analytics.py)、[建行验收](CONSUMPTION_CCB_DUAL_FORMAT_ACCEPTANCE.md) | [#178](https://github.com/song-buaa/WealthPilot/pull/178) 已合入；最新生产注册含消费工具，正式入库、调度与自然运行按各自收据判定。 |
| 4.9 养老规划 | [WealthService](../backend/services/wealth_service.py)、[三大支柱统一资产视图](ARCHITECTURE_CURRENT.md#49-三大支柱统一资产视图-v10) | 复用已登记养老资产、时效及金额级关联，返回三支柱已登记金额与质量限制。完整养老规划按需开展。 |
| 4.10 住房规划 | [WealthService](../backend/services/wealth_service.py)、[原资产负债口径](ARCHITECTURE_CURRENT.md#8-分层依赖与数据权威)、`get_manual_wealth_items` | 复用既有住房公积金及资产负债读取能力，实际账户覆盖待核查；住房专项资金、房产、贷款及规划按真实需求建设，不代表独立住房服务已实现。 |
| 4.11 综合财务管理 | [WealthService](../backend/services/wealth_service.py)、[日报归档](../backend/services/daily_wealth/service.py)、[八章模板](../backend/services/daily_wealth/render.py)、`get_wealth_overview` | #295 每日完整冻结与报告候选复用原 B-1；[时点/口径/归档合同](ARCHITECTURE_CURRENT.md#每日资产负债报告-v10295)。生产自然归档及 ChatGPT 无人值守推送独立验收；原 Web 不变。 |

## 专项入口与公开合同

Binance Spot 只读账户接入复用[原同步](../backend/services/restricted_sync.py)、[来源Adapter](../backend/services/broker_sync/binance/sync_service.py)、原U0/U1/B2、Classification和FX；BTC/USDT及原生USD余额、BTCUSDT成交，原Web/MCP与B3/C消费；账户TRD_GRP不作Key权限判断，缺报价资产的数量/UNKNOWN留在原Run，observed_rows保留Last-good。成本 UNKNOWN、四列 nullable 迁移与原首次接入门禁见[接入合同](BINANCE_SPOT.md)。凭据复用原`.env`加载与`BINANCE_UID/BINANCE_API_KEY/BINANCE_API_SECRET`，Portfolio归属沿原Owner；无交易Adapter、独立账本。

WP-286 R03 修订同一入口的[钱包估值口径](BINANCE_SPOT.md#登记钱包估值)。原 Spot 库存仍供策略取可用量。账户估值沿同户 [Run 钱包核对](../backend/services/broker_sync/binance/wallet_valuation.py)按底层币种汇总现货、活期及 U 本位净权益，LD 只作凭证。原 MCP 查询按账户引用与全量共用该账本。分类、策略资金归属、期间本金和正式收益仍需各自独立证据。

WP-335 日报在[原收证窗口](../backend/services/portfolio_history/wallet_close.py)核验同户 U 本位权益。[收支和成交原件](../backend/services/portfolio_history/um_income_archive.py)供[按原币核对持仓与损益](../backend/services/portfolio_history/um_bridge.py)，消费及缺证规则见[合约收益](BINANCE_SPOT.md#同户合约收益)。沿用原条件参考及日报，无新调度或交易入口。

历史 S3 P2 本地研究候选沿[原Financial Research](../backend/services/market_data/financial_research.py)增加显式同EPS窗口的经营流量桥，复用[原估值/排序](../backend/services/market_data/quality_valuation.py)和[归档](../backend/services/quality_valuation_research.py)；[薄研究适配](../backend/services/s3_operating_research.py)消费公司特定经营dossier，提供五年收入/利润率/below-line/股份路径、联合敏感性、反推和新旧对照，不改变原事实信任Owner、四底线或旧方法。仅显式内部CLI，非生产MCP；实装边界、独立复算和未知见[S3 P2说明](v4.3/S3_P2_OPERATING_RESEARCH.md)。P2.1增量在原SEC Owner增加opt-in `asfiled_annual_eps()`及原S3适配中的披露时钟/稀疏年度PE校准，已知未桥接跨类别权益事件拒绝可比回报，默认财务事实链不变；沿同一说明与CLI，不新增入口平台。本地工程和专业评分单独留证，不表示完整盈利预测、8分达标或交易资格。

### 4.1 Data Center 能力建设原则

以真实应用场景决定建设范围。优先选择满足需求且接入、研发、维护成本最低的方案，充分复用现有 Alpha Vantage Premium、券商 API 和已验证的数据源。应用优先使用现有 MCP 入口和数据路径，只有明确需要时才扩展工具或架构。来源、时效、质量及覆盖限制以实际证据披露。供应商 API 清单用于发现可复用能力，建设顺序由实际业务价值决定。

### 4.7 期间收益确定性计算（C）

- 权威入口：[Backend query_performance](../backend/services/portfolio_history/period_performance.py)、[期间输入/输出合同](../backend/services/portfolio_history/period_performance_contracts.py)。由 4.7 维护计算，复用 4.1 同一只读事务的日边界和期间经济事实，4.0 直接消费结果。[C 合同及隔离验收](PERIOD_PERFORMANCE_C.md)。
- 覆盖：CNY 净收益、自然日初权重 Modified Dietz（组合/账户）、类别/标的贡献和已证清仓。六来源显式质量；缺资金流、FX 或边界保持部分或未知。当前盈亏与原成交成本合同不变。
- 已绑定老虎证券→汇丰银行的港元出金可由原定时归档的证券资金明细、已完成出金记录及银行原通知唯一互证。周报第五章标明条件匹配，组合本金按已证双腿抵销，歧义保留待核。

### 4.1 每日投资资产状态（4.7 B-1）

[日状态服务](../backend/services/portfolio_history/daily_state.py)在原 Backend APScheduler 00:10 BJT 对 00:00 BJT 边界留存六个已登记来源，原持仓、现金及手工事实经既有 U1 只读投影提取。附加表 `portfolio_daily_asset_states` 按组合、业务日期及修订保留原时钟和证据。共享库显式迁移、原 #100 初始记录及部署验证后再启用写入。六组缺一仍留原因。B-1 不新增 MCP 入口或收益计算。 [主要证券账户收益证据](B2_IMPLEMENTATION.md#期间收益证据)复用原 Flex 下载及国金原生明细，账户、日期、原币和净值分别校验，不从空段推断覆盖。 B-2 在原表读事务内将 2027-01-01 BJT 日界同时解析为 12 月期末与 2027 年期初。历史结果可按原修订读取。年切后可通过原 `manage_daily_asset_state.py revise-annual` 命令预检已存 U1 的 ID 和 SHA-256；预检需期望修订号，正式追加还需显式 `--apply`。确切已存原件可更正既有 COMPLETE；新修订按自身证据标记质量，原修订永久保留。自然留存仍不会改写 COMPLETE。 #227 在同一年度边界保留完整财富 U1，独立展示登记金额和截止资格。新绑定上的仅非投资订正沿原命令、精确源指纹和修订闸门追加，12 月期末和 2027 年期初读取同一新版本，4.7 投资证明继续复用已验证的原边界。没有确认的结算、融资或在途金额保持未知。 原固定财富 Web 与 MCP 在提供年度 U1 时附回同一年度版本、原观察总额、截止登记分项与已核小计；正式核心净资产在覆盖不完整时仍未知。晚到的人民币原件可沿原命令提交经复核、与精确 U1 绑定的清单与原件；投资修订需显式走原 B-2 投资检查。参见[生产迁移指南](B0_PRODUCTION_RUNBOOK.md)。

#227 只在原年度首次留存中引用同组合前一业务日内先于截点的完整普通 U1。无时区手工登记须逐项身份、业务日、核验及金额原事实一致才可按先前观察给条件估值，保留原时钟、引用及原文摘要。已校准多币种存款仅按各腿原币及截止前可核汇率勾稽，同账户一次汇总。保障型养老累计保费只作登记参考。未证的行情、资金及净值仍受原资格约束。

## MCP 工具清单

4.4 运营候选 WP-QUANT-CHAT R01（私有实名源，默认关闭，未纳入已发布数量）见[操作合同、验收及恢复](v4.4/QUANT_CHAT_R01.md)。4.0 共用原 MCP 服务和独立业务子进程，4.3 保留 Policy 全部正式资格。读模式仅增加 `get_strategy_status`（M6、Astar 双顶做空策略、Earn、GLDM，缺证保留 PARTIAL）和 `preview_strategy_config`（配置变更前后及影响，无订单）。Owner 模式可注册 `commit_strategy_config`，核验本人独立签署的单字段运营限制并追加私域版本，交易与资金操作权限增量为零。查询与预览不发单、不刷新账户；读者模式无签发能力。实现见[注册入口](../pocs/chatgpt_skills/quant_chat.py)、[策略原链消费](../backend/services/action/quant_ops.py)、[月检提醒](../backend/services/action/quant_review.py)。历史基数和实际已发现工具分别留证，启用须走 PM 受保护发布。

历史首次盘点以主线 `5237a890768be24f0d52d3ce5464e1f7e15e4356` 的注册代码为准。生产启用状态来自 2026-12-01 #170 生产读回与私有 ChatGPT 工具发现，共确认 29 项。2026-12-02 的 #181 发布读回为 35 项；行情与消费已进入生产注册清单，实际业务与定时运行资格按交付收据判定。数量用于追溯读回。公开 Schema、描述、参数、注解及错误码以代码为唯一权威。下表保留原技术 Owner；括号内为正式业务归属。

**2026-12-20 全局 MCP 审计：PASS_WITH_LIMITS（PO 已批准）。** 审计主线 `44f03c78ed37d7fe4a3d58b85a5a0c58e24dd363`；[#295/#297 生产注册回执](https://github.com/song-buaa/WealthPilot/issues/295#issuecomment-7860660837) 为 52 项，[#300 生产回执](https://github.com/song-buaa/WealthPilot/pull/300#issuecomment-7863461759) 未改变注册。本轮实际客户端发现 52 项，与原登记 54 项逐名对账：52 项正式生产发现、2 项恒生条件注册候选未发现，后者单列；不计隔离测试或历史 PoC。全量分类 A 独有核心 40、B 官方覆盖主要交互用途 1、C 部分重复 10、D 已证低价值且无有效消费者 0、E 证据不足 1。**全部 52 项保留，不启动退役或重构。** 该数量仅为审计时间点证据，不是运行时恒定值或新增门禁。

- 验证限制：本轮继承已留档的生产原始 tools/list 回执，未重新向 Mini 发出全量 JSON-RPC tools/list；直接发现当前客户端合同并少量只读抽查，不等于逐项真实业务验收、全部配置/依赖或调用频率已验。下表“生产发现”仅表示上述注册/客户端证据，不授权写入、同步、研究或交易，不提升原数据资格；保留原专项的条件和未验收限制。
- 重复能力维护：IBKR 官方 MCP 单账户交互优先择优使用，继承 4.1 专项 PASS_WITH_LIMITS；Gateway/TWS、Flex 与官方 MCP 长期共存，保留后台及历史链路。Alpha Vantage 官方直接查询基础财务/ETF/行情，`get_market_data` 主要交互用途 B（同源 AAPL overview 实调字段一致，WP 明确数据时点 UNKNOWN 等限制）；保留标准化、缓存、内部证据与数据资格。行情 `get_market_quote` / `get_market_kline` 等 C，Binance 官方公开现货/合约行情及 BTC 60 根月线真实验证，批量参数错误如实保留；不等于私人账户、历史/无人值守替代。账户读取、委托和成交查询与 IBKR 有部分重复，不替代跨账户、归档、资格、同步及专业计算。原生 ChatGPT 的一般研究、文件、计算、展示、提醒优先复用，不等于正式 Policy、账本、冻结工件或授权合同。其余官方工具合同、第三方文档或推测按证据等级使用，不视为实调等价。
- `analyze_position` 为 E，暂保留同步兼容，消费者证据不足为非阻断维护项；不单独立项。其他历史兼容、导出等按真实需求维护，无退役任务。4.0 按[复用治理 V1.1](PROJECT_GOVERNANCE.md#复用优先与外部成熟能力评估)季度轻量复核和按需复核，不新增调度。

`KEEP` 保留，`IMPROVE` 下次触及该入口时改进表达或边界，`CONSOLIDATE` 评估收敛重复入口，`REVIEW` 先核实范围和调用者，`RETIRE` 仅在替代路径、兼容性及调用者核实后考虑退役。历史建议须服从本次 PO 保留决策。所有建议均不改变注册、权限或行为。

### 正式生产

手工资产维护（4.1 牵头，4.0 公共合同）由明确的余额更新请求触发。图片和 PDF 是资料，不能代替确认。读取当前手工资产，逐项核对唯一标识、版本、币种和资格，再用预览工具传 1 至 50 项 updates（原币 original_value 非负十进制字符串，最多两位小数，value_as_of 为 YYYY-MM-DD，update_source 为 MANUAL、SCREENSHOT 或 PDF）。展示全部新旧金额、日期、来源、折算与限制。等待用户在新消息中逐字回复 required_confirmation，之后提交原 preview_token、fingerprint 与 confirmation。禁止代填、预先授权和静默重试新预览。15 分钟过期或冲突须重新预览确认。丢失响应重试同一凭证，核对原回执与最新余额。服务端核对文本与批次，不能独立证明发言人身份。独立桥按原条件配置，服务端注册与客户端发现分别验收。


通用入口由 [ChatGPT Skills Server](../pocs/chatgpt_skills/server.py) 注册。存量、分析及组合计算按需经 [Business Worker](../pocs/chatgpt_skills/worker.py) 复用原服务。异步单标的 Worker/持久结果、S3 归档、E1 写入、组合预览和同步各用原私有配置与授权。间接访问外部只读数据或研究额度的入口按实际效果列示。

| 工具 | 用途 | Owner | 实现入口 | 权限及主要效果 | 状态与首次建议 |
| --- | --- | --- | --- | --- | --- |
| `get_wealth_overview` | 综合财务资产负债摘要，支持既有固定视图 | Wealth（4.11） | [PoC02 只读计算](../pocs/poc02_wealth_mcp/reader.py)、[固定视图](../app/asset_views.py) | 只读，CNY 最小单位 | 生产 · KEEP |
| `get_retirement_overview` | 三支柱登记总额、各支柱及第三支柱分类明细、日期与覆盖 | 养老规划（4.9）；财富事实（4.11）及持仓事实（4.1） | [WealthService](../backend/services/wealth_service.py)、[Reader](../pocs/chatgpt_skills/reader.py)、[MCP 协议回归](../pocs/chatgpt_skills/test_protocol.py) | 私有存量只读、CNY 整数分、原币元；保留 UNKNOWN 及 Last-good | 生产发现 · KEEP；真实业务验收按 #213 原收据 |
| `get_manual_wealth_items` | 手工资产、负债及纳入范围，当前读取含 asset_ref、record_version、update_eligible、update_block_reason、last_update_source 和 audit_ref | Wealth（4.11） | [Reader](../pocs/chatgpt_skills/reader.py)、[WealthService](../backend/services/wealth_service.py) | 私有只读 | 生产 · KEEP |
| `get_investment_details` | 已存持仓、仓位、盈亏和来源日期 | Portfolio（4.1） | [Reader](../pocs/chatgpt_skills/reader.py)、[PortfolioService](../backend/services/portfolio_service.py) | 私有只读，按不透明账户引用；沿用只读估值来源 | 生产 · KEEP |
| `get_trade_and_sync_status` | 已存订单、成交及持仓同步覆盖，另可读取指定账户或 Run | Trade / Sync（4.1） | [Trade Status](../app/trade_status.py)、[Account Run](../backend/services/broker_sync/account_sync.py) | 默认订单及普通账户分支只读存量；Binance 显式 `account_sync.earn` 读取USDT活期观察，可选 `refresh_quote=true` 只读刷新APR（待专业验收） | 生产 · KEEP，账户分支待验收 |
| `start_account_sync` | 按用户请求刷新一个配置账户 | Broker Sync（4.1） | [原 Executor](../backend/services/restricted_sync.py) | 私有桥、已启用账户范围、请求 ID、外部只读请求与本地持久化 | 生产发现 · KEEP；仅原授权、启用账户与回执 |
| `preview_manual_wealth_update` | 预览现有合格手工财富记录的估值变更 | Wealth Data（4.1） | [手工估值 MCP 合同](../pocs/chatgpt_skills/manual_wealth.py) | 当前 Portfolio、版本及原币绑定，仅经独立鉴权的本机桥生成预览 | 生产发现 · KEEP；原鉴权和启用条件不变 |
| `commit_manual_wealth_update` | 提交用户明确确认的手工估值变更 | Wealth Data（4.1） | [手工估值桥](../backend/api/wealth.py) | 原预览令牌、指纹和当次用户确认原文，限制在当前 Portfolio；不改历史快照 | 生产发现 · KEEP；原确认、写入口条件不变 |
| `preview_hsbc_statement` | 按用户上传的 HSBC 香港原月结单 PDF，或已确认日期及现有三分量原币余额生成更新预览 | Wealth Data（4.1） | [月结单 MCP 合同](../pocs/chatgpt_skills/hsbc_statement.py) | ChatGPT 文件引用、独立启用、固定官方 HTTPS 宿主，预览不更新余额 | 生产发现 · KEEP；真实附件资格按原收据 |
| `commit_hsbc_statement` | 提交用户逐字确认的 HSBC 月结单更新 | Wealth Data（4.1） | [月结单私有桥](../backend/api/hsbc_statement.py) | 同一 Portfolio、原预览令牌及指纹；复用原私有桥；4.1 负责 15 分钟有效期和幂等回执 | 生产发现 · KEEP；原确认和写入口条件不变 |
| `preview_guojin_manual_update` | 预览国金人工校准或已观察成交及资金事实 | Wealth Data（4.1） | [MCP 合同](../pocs/chatgpt_skills/guojin_manual.py) | 原私有鉴权及绑定 Portfolio，业务服务核实账户身份、原币及证据，不下单或同步 | 生产发现 · KEEP（#293）；按原预览条件 |
| `commit_guojin_manual_update` | 提交同一国金人工记录预览 | Wealth Data（4.1） | [私有桥](../backend/api/guojin_manual.py) | 原预览令牌、指纹及实际用户逐字确认，业务服务负责事务与幂等，不执行交易或资金操作 | 已生产启用（#293），真实确认、重复提交验收通过 |
| `get_open_orders` | 按需查当前活动委托，默认查已接入券商，可按券商及标准证券代码筛选 | Trade / Sync（4.1） | [活动委托投影](../backend/services/action/open_orders.py)、[受保护 Loopback 桥](../pocs/chatgpt_skills/prepare.py) | 私有外部只读，账户绑定；IBKR、Tiger 账户范围，Binance 限 BTCUSDT Spot，国金未接入。按券商区分空、失败及部分覆盖；无订单或同步写入 | 生产发现 · KEEP / C；需真实配置与 `--prepare-config`，真实读取按原收据 |
| `get_trade_history` | 已入库成交事实和确定性成本归因 | Portfolio History（4.1） | [Reader](../pocs/chatgpt_skills/reader.py)、[历史事实](../backend/services/portfolio_history) | 私有只读，无导入或刷新 | 生产 · KEEP |
| `get_instrument_tradability` | 账户与标的的可交易证据 | Instruments（4.1） | [Reader](../pocs/chatgpt_skills/reader.py)、[Tradability](../backend/services/instruments/tradability.py) | 只读；可经受保护 prepare 桥查询券商合约元数据；证据不足保留 UNKNOWN | 生产 · IMPROVE |
| `prepare_trade_confirmation_link` | 已明确参数生成 Web 预填链接 | Action / ExecutionBatch（4.5） | [链接适配](../pocs/chatgpt_skills/trade_link.py)、[Web 接力](../backend/services/execution_batch/link_handoff.py) | 参数校验和 URL 生成，无草稿落库或券商调用，确认在 Web | 生产 · KEEP |
| `prepare_asset_analysis` | 仅在确需新视图且刷新获授权时建立，优先复用合格 snapshot_id | U1 / Sync（4.1） | [Prepare 桥](../pocs/chatgpt_skills/prepare.py)、[AssetAnalysisPreparation](../backend/services/asset_analysis.py) | 可访问已配置券商并写入同步事实及视图；独立鉴权，同请求 ID 幂等 | 生产 · KEEP，需 `--prepare-config` |
| `start_position_analysis` | 启动一次单标专业研究 | L1 / PEER（4.2） | [PositionJobs](../pocs/chatgpt_skills/position_jobs.py)、[分析适配](../pocs/chatgpt_skills/analysis.py) | 可能访问 Provider 和付费模型，持久化私有作业及结果，无交易 | 生产发现 · KEEP；原非只读、非破坏注解及客户端确认/限制保持 |
| `get_position_analysis_result` | 用原作业 ID 读取进度和 Reader/Audit 报告 | L1（4.2） | [PositionJobs](../pocs/chatgpt_skills/position_jobs.py) | 读取已有结果，恢复时可更新同一私有作业回执及样本记录，无新研究或模型 | 保留读取注解以兼容既有取回，描述披露同一作业回执和样本恢复 |
| `analyze_position` | 同步单标研究兼容入口 | L1 / PEER（4.2） | [分析适配](../pocs/chatgpt_skills/analysis.py)、[原专业服务](../backend/services/position_analysis.py) | 可能调用 Provider 和付费模型，无交易 | 生产兼容 · KEEP / E；消费者证据不足，非阻断维护，不启动退役，无自动回退 |
| `get_weekly_investment_records` | 4.5 周度管理 SOP、模板、正式计划/复盘、[收益周报](../backend/services/portfolio_history/weekly_job.py)及前四周窗口 | 4.5 Weekly Investment | [记录服务](../backend/services/weekly_investment/service.py)、[MCP](../pocs/chatgpt_skills/weekly_investment.py) | 私有只读，无 Provider/Worker/写入；缺周和损坏单列 | 生产发现 · KEEP；需独立私人归档根 |
| `get_report_workflow` | 按北京业务截止日读取 V2 正式报告、显式草稿或输入资格 | 4.0 公共 MCP / WP-305 | [报告合同](../pocs/chatgpt_skills/report_workflow.py) | 默认正式档，只读，无刷新；`html_input` 是独立日报输入，不替换旧日/周历史；输入资格不代表正式确认；投资输入 `metrics.report.trade_activity` 复用历史成交与覆盖证据，逐笔损益不并入期间收益，缺证不视为无成交 | 兼容生产接入；正式切换待真实验收 |
| `get_report_workflow_html` | 按明确日界及修订读取同一已保存 HTML 工件 | 4.0 公共 MCP / WP-305 | [日报 HTML 合同](WP305_DAILY_HTML.md) | 私有 owner；默认仅正式档，显式草稿；嵌入资源 SHA-256 与确认指纹绑定，可选现有 Tailnet owner 专用只读链接，无公开 URL、不重渲染、不写入 | 候选工程实现；真实客户端文件及独立产品验收待通过 |
| `preview_report_workflow` | 冻结并留存报告草稿及完整业务内容指纹，等待用户确认 | 4.0 公共 MCP / WP-305 | [报告服务](../backend/services/weekly_investment/report_workflow.py) | 私有 Portfolio 及独立写入开关；R1/R2 原读者资格与证据绑定；无交易权限 | 兼容生产接入；正式切换待真实验收 |
| `commit_report_workflow` | 用户明确确认后归档同一报告版本 | 4.0 公共 MCP / WP-305 | [报告合同](../pocs/chatgpt_skills/report_workflow.py) | 确认指纹、原文、版本、R1/R2 来源及依赖校验；合格确认幂等恢复 | 兼容生产接入；正式切换待真实验收 |
| `get_daily_wealth_report` | 按北京业务日读取正式财富日报及修订，或按日期区间读取归档摘要和趋势 | 4.11 综合财务管理 | [MCP 合同](../pocs/chatgpt_skills/daily_wealth.py) | 绑定 Portfolio，私有归档只读，保留缺日和质量；不生成、不写入、不刷新 | 生产发现 · KEEP；#295/#297 归档读取实际抽查，质量按原结果，不证明无人值守推送 |
| `preview_weekly_investment_record` | 冻结完整计划/复盘及版本 | 4.5 Weekly Investment | [原确认模式适配](../backend/services/weekly_investment/service.py) | 有界内存状态，15 分钟，无持久化 | 生产发现 · KEEP；独立写开关与原预览条件 |
| `commit_weekly_investment_record` | 保存并读回明确确认的冻结版本 | 4.5 Weekly Investment | [私人归档](../backend/services/weekly_investment/archive.py) | 仅私人 Markdown 归档，持久幂等，无投资决定或执行权限 | 生产发现 · KEEP；独立写开关及原确认条件 |
| `review_portfolio` | 分析已有组合，用既有 U1 可读取配置偏差和集中度 | Portfolio / Allocation / PEER（4.5） | [分析适配](../pocs/chatgpt_skills/analysis.py)、[Allocation](../backend/services/allocation_service.py) | 新分析可能使用付费模型及 Provider，无隐式 prepare 或交易 | 生产 · KEEP |
| `analyze_performance` | 当前持仓账面盈亏与贡献 | Portfolio / PEER（4.7） | [分析适配](../pocs/chatgpt_skills/analysis.py)、[原分析引擎](../decision_engine/llm_engine.py) | 新分析可能使用付费模型及 Provider，无历史 TWR/MWR 或交易 | 生产 · KEEP |
| `get_investment_performance` | 按历史期间读取组合、账户、类别及标的收益与来源质量 | 4.7 计算 / 4.0 MCP | [Server](../pocs/chatgpt_skills/server.py)、[Reader](../pocs/chatgpt_skills/reader.py) | 绑定现有 Portfolio 和只读事务，金额、收益率和覆盖状态由 4.7 返回；显式 `include_broker_reference` 可返回独立的券商参考与账户条件估算，均不提升正式收益资格 | 已上线；原生参考需私有证据配置 |
| `get_investment_policy_context` | 已验证 ACTIVE Policy、当前或历史风险投影及可选投资辅助决策证据 | Investment Policy / Allocation（4.3） | [Policy Runtime](../backend/services/investment_policy/runtime.py)、[Allocation](../backend/services/allocation_service.py) | 私有只读，无签发、启用或新快照 | 生产 · KEEP，需政策库绑定 |
| `evaluate_rebalance_budget` | 已拨美股 ETF 子预算的分配、缺口及条件卖额。仅 Policy 配置下注册 | S7（4.5） | [纯算](../backend/services/execution_plan/rebalance.py)、[只读合同](ARCHITECTURE_CURRENT.md#s7-共享预算) | 仅已拨 ETF 预算的确定性只读计算，统一 Policy 约束，无交易 | 生产发现 · KEEP；按原 S7 合同及配置 |
| `evaluate_execution_plan` | 已有目标后的分批、进度、到期及同基准比较 | S6（4.5） | [纯算](../backend/services/execution_plan/evaluation.py)、[入口](../pocs/chatgpt_skills/execution_plan.py)、[消费 SOP](S6_EXECUTION_PLAN.md) | 仅显式输入，无 Worker、账户读取、写入或交易权限 | 生产发现 · KEEP；自然业务验收按原收据 |
| `simulate_portfolio_transition` | 基于当前登记组合或显式历史 U1 与 ACTIVE Policy 比较多阶段 A/B 情景 | Allocation D（4.5） | [Allocation](../backend/services/allocation_service.py)、[场景内核](../backend/services/allocation_scenarios.py) | 纯计算及既有数据读取，无模型、同步或执行 | 生产 · KEEP，需政策库绑定 |
| `get_investment_thesis` | 历史单标 Thesis 与不可变版本 | E1（4.2） | [E1 适配](../pocs/chatgpt_skills/investment_thesis.py)、[ThesisStore](../backend/services/investment_thesis/store.py) | 私有只读 | 生产 · KEEP，需 E1 库 |
| `get_investment_reviews` | 既有单标 Review、原专业结果及限制 | E1（4.2） | [E1 适配](../pocs/chatgpt_skills/investment_thesis.py)、[ThesisStore](../backend/services/investment_thesis/store.py) | 私有只读，无自动研究 | 生产 · KEEP，需 E1 库 |
| `get_due_investment_reviews` | 已登记待复核提醒及事件去重页 | E1（4.2） | [E1 适配](../pocs/chatgpt_skills/investment_thesis.py)、[ReviewMonitorStore](../backend/services/investment_thesis/monitoring.py) | 私有只读，无主动扫描或通知 | 生产 · KEEP，需 E1 库 |
| `preview_e1_record` | 预览单标关键信息及将保存的内容 | E1（4.2） | [E1 适配](../pocs/chatgpt_skills/investment_thesis.py)、[ResearchBridge](../backend/services/investment_thesis/bridge.py) | 预览，无持久写入；预览结果不能代替人工确认 | 生产 · KEEP，需 E1 库及写入口配置 |
| `commit_e1_record` | 人工确认后追加私有 Thesis/Review | E1（4.2） | [E1 适配](../pocs/chatgpt_skills/investment_thesis.py)、[ResearchBridge](../backend/services/investment_thesis/bridge.py) | 显式私有研究写入，绑定原预览及本次人工确认 | 生产 · IMPROVE，修订与实测启用状态不符的历史描述；需 E1 库及写入口配置 |
| `get_portfolio_review_followups` | 组合决策历史、待办、风险候选及既有执行复核 | E1 / 组合 E/F（4.5） | [E/F 适配](../pocs/chatgpt_skills/investment_thesis.py)、[执行复核](../backend/services/investment_thesis/reconciliation.py) | 私有只读，多种查询互斥，无同步、交易或状态推进 | 生产 · IMPROVE，明确记录、正式风险、执行复核三种输入的区别；需 E/F 权限及原库绑定 |
| `preview_portfolio_review_decision` | 复用既有 B/C/D 输入预览组合决定 | E1 / 组合 E（4.5） | [E/F 适配](../pocs/chatgpt_skills/investment_thesis.py)、[PortfolioGovernance](../backend/services/investment_thesis/portfolio.py) | 只预览，生产确认在私有 Web | 生产 · KEEP，需 E/F preview 权限及原库绑定 |
| `start_company_pool_research` | 启动 S3 公司池比较研究 | S3（4.4） | [公司池适配](../pocs/chatgpt_skills/company_pool.py)、[S3 入口](../backend/services/s3_research_entry.py) | 可能调用行情及财务 Provider 并占用相应配额，写私有冻结研究归档，无资金或交易操作 | 生产 · KEEP，需 S3 归档根 |
| `get_company_pool_research_result` | 用原作业 ID 取当前进程的公司池进度/报告 | S3（4.4） | [公司池适配](../pocs/chatgpt_skills/company_pool.py)、[ProcessLocalPositionJobs](../pocs/chatgpt_skills/position_jobs.py) | 只读取回，可清理进程内过期结果，无新研究；已知工件 ID 可走归档读取 | 生产 · KEEP，需 S3 归档根 |
| `read_company_pool_research` | 用已有工件 ID 读回公司池归档 | S3（4.4） | [公司池适配](../pocs/chatgpt_skills/company_pool.py)、[归档复验](../backend/services/quality_valuation_research.py) | 私有只读，匹配方法时可离线复算，无 Provider | 生产 · KEEP，需 S3 归档根 |
| `query_research_evaluations` | 分页读 L1 样本、评分及报告哈希 | L1 质量评测（4.2） | [评测适配](../pocs/chatgpt_skills/research_evaluation.py)、[SampleStore](../backend/services/research_evaluation.py) | 读私有样本，无新研究；首次可初始化私有评测目录 | 生产 · KEEP，使用现有 L1 作业存储 |
| `export_research_evaluations` | 私有分页导出原问题、报告和评测反馈 | L1 质量评测（4.2） | [评测适配](../pocs/chatgpt_skills/research_evaluation.py)、[SampleStore](../backend/services/research_evaluation.py) | 私有只读，返回更完整资料；数据留在原私有授权边界 | 生产 · REVIEW，核实日常摘要和完整导出的最小暴露；使用现有 L1 作业存储 |
| `save_research_evaluation` | 为既有样本追加 AI 初评或人工自报评审 | L1 质量评测（4.2） | [评测适配](../pocs/chatgpt_skills/research_evaluation.py)、[SampleStore](../backend/services/research_evaluation.py) | 追加私有评测；不执行模型或写 E1 | 生产 · KEEP，使用现有 L1 作业存储 |
| `save_research_feedback` | 追加用户反馈或经人工自报的交付稿 | L1 质量评测（4.2） | [评测适配](../pocs/chatgpt_skills/research_evaluation.py)、[SampleStore](../backend/services/research_evaluation.py) | 追加私有反馈；保留来源资格和原评审 | 生产 · KEEP，使用现有 L1 作业存储 |

消费工具按 [消费适配](../pocs/chatgpt_skills/consumption.py) 的 `WEALTHPILOT_CONSUMPTION_MCP_BRIDGE_FILE` 条件注册。正式入库与 09:00 调度各受原明确开关及实际验收约束；#170 时均 OFF，该记录属于历史基线。行情注册及客户端发现见 [#174 验收](https://github.com/song-buaa/WealthPilot/pull/174#issuecomment-7304812527)。

| 工具 | 用途 | Owner | 实现入口 | 权限及主要效果 | 状态与首次建议 |
| --- | --- | --- | --- | --- | --- |
| `start_consumption_sync` | 显式启动私人账单采集与入库 | 消费分析（4.8） | [消费同步 Worker](../backend/services/consumption/gmail_sync.py)、[私有 API](../backend/api/consumption_mcp.py) | 已确认的异步写入，可能读取 Gmail 及写消费库；需原授权、写开关和请求幂等 | 生产注册 · KEEP，写入和调度另行判定 |
| `get_consumption_status` | 按运行 ID 查同步，或读覆盖和质量 | 消费分析（4.8） | [私有 API](../backend/api/consumption_mcp.py) | 私有只读，无隐式同步 | 生产注册 · KEEP，写入和调度另行判定 |
| `get_consumption_statistics` | 读日期范围内净消费、分类和趋势 | 消费分析（4.8） | [私有 API](../backend/api/consumption_mcp.py)、[Analytics](../backend/services/consumption/analytics.py) | 私有只读 | 生产注册 · KEEP，写入和调度另行判定 |
| `list_consumption_details` | 按日期、账户、金额等筛选消费明细或候选 | 消费分析（4.8） | [私有 API](../backend/api/consumption_mcp.py)、[候选复核](../backend/services/consumption/candidate_review.py) | 私有只读，无分类或候选状态写入 | 生产注册 · KEEP，写入和调度另行判定 |
| `get_market_quote` | 有限标的批量行情及报价质量。可选 `session=current` 查询美股当前盘前或盘后，默认 `regular` | 市场数据（4.1） | [Server](../pocs/chatgpt_skills/server.py)、[Worker](../pocs/chatgpt_skills/worker.py)、[QuoteService](../backend/services/market_data/quote_service.py) | 可访问只读行情源，保留延迟、来源和失败状态；不接账务同步 | 生产 · KEEP / C，ChatGPT 发现及调用已验收（#174）；通用交互优先官方 |
| `get_market_kline` | 受限历史 K 线与报价口径 | 市场数据（4.1） | [Server](../pocs/chatgpt_skills/server.py)、[Worker](../pocs/chatgpt_skills/worker.py)、[Public Kline](../backend/services/market_data/public_kline.py) | 可访问只读行情源，按口径返回；count 默认 100、范围 1–500，显式起止仍受 count 限制。先核完整 bar 与覆盖，资格见返回证据及已签发方法 | 生产 · KEEP / C，ChatGPT 发现及调用已验收（#174）；通用交互优先官方 |
| `get_market_data` | 独立查询分析师目标价与五档评级、收入/EPS 预测、估值、三类报表、历史 EPS 与 ETF 成分 | 市场数据（4.1），MCP 合同（4.0） | [Server](../pocs/chatgpt_skills/server.py)、[Worker](../pocs/chatgpt_skills/worker.py)、[独立查询](../backend/services/market_data/standalone.py)、[AV 原端点](../backend/services/market_data/av_fundamentals_service.py) | 同类 1–5 个明确 US 市场标的，逐标返回状态。按需使用 AV 原端点、缓存与进程内节流。无 LLM、专业研究、同步、持久业务写入或交易 | 生产发现 · KEEP / B；同源真实对比见本次审计，停止无差异化端点扩建 |

### 条件注册候选（不计 52 项）

下列 2 项在 Registry/源码中已有登记，2026-12-20 当前客户端未发现；默认关闭，保持原有注册、启用及验收条件，不推定未来不可用。

| 工具 | 用途 | Owner | 实现入口 | 权限及主要效果 | 状态与首次建议 |
| --- | --- | --- | --- | --- | --- |
| `preview_hang_seng_cn_statement` | 预览用户上传的恒生银行中国月结单与现有资产差异 | Wealth Data（4.1） | [MCP 合同](../pocs/chatgpt_skills/hang_seng_cn_statement.py) | 现有私有桥及固定官方附件宿主，必须预先绑定同一 Portfolio 的银行子账户 | 候选 · 默认关闭 |
| `commit_hang_seng_cn_statement` | 提交用户逐字确认的恒生结单校准 | Wealth Data（4.1） | [私有桥](../backend/api/hang_seng_cn.py) | 原预览令牌、指纹和确认，十五分钟有效并保留幂等回执 | 候选 · 默认关闭 |

### 隔离测试与历史入口

主 Server 的 Mock 交易工具始终在真实配置分支返回之后注册。E/F 的组合确认则仅在隔离能力开启时注册。两个 PoC Server 有各自的注册空间，PoC02 同名接口和其仍被正式 Server 复用的读取实现要分别看待。

| 工具 | 用途 | Owner | 实现入口 | 权限及主要效果 | 状态与首次建议 |
| --- | --- | --- | --- | --- | --- |
| `create_trade_draft` | Mock 预览工作流建立待确认草稿 | Action / Mock（4.5） | [Mock Workflow](../pocs/chatgpt_skills/trades.py) | 隔离草稿写入，不提交订单 | 测试专用 · KEEP |
| `get_trade_preview` | Mock 待确认草稿及原风控预览 | Action / Mock（4.5） | [Mock Workflow](../pocs/chatgpt_skills/trades.py) | 隔离只读，返回预览哈希 | 测试专用 · KEEP |
| `confirm_trade` | 复核隔离精确预览后的模拟提交 | Action / Mock（4.5） | [Mock Workflow](../pocs/chatgpt_skills/trades.py) | 只允许 Mock，按原显式确认及原风控运行 | 测试专用 · KEEP |
| `get_trade_order_status` | 更新并读回 Mock 订单状态 | Action / Mock（4.5） | [Mock Workflow](../pocs/chatgpt_skills/trades.py) | 隔离状态/成交/审计写入 | 测试专用 · KEEP |
| `commit_portfolio_review_decision` | 验证组合决策的预览后确认写入 | E1 / 组合 E（4.5） | [E/F 适配](../pocs/chatgpt_skills/investment_thesis.py)、[PortfolioGovernance](../backend/services/investment_thesis/portfolio.py) | 只在隔离配置开放写入；生产确认在私有 Web | 测试专用 · KEEP |
| `get_synthetic_wealth_summary` | 合成 CNY 财富摘要，验证连接和拒绝边界 | PoC01 / MCP 测试（4.0） | [PoC01 Server](../pocs/poc01_private_mcp/server.py) | 合成只读，无业务库或账户 | 测试专用 · KEEP |
| `get_wealth_overview`（PoC02） | 早期独立 Server 提供资产负债摘要，支持合成及显式真实只读 | Wealth / PoC02（4.11） | [PoC02 Server](../pocs/poc02_wealth_mcp/server.py)、[PoC02 Reader](../pocs/poc02_wealth_mcp/reader.py) | 合成或独立配置的只读入口 | 历史兼容 · CONSOLIDATE，评估独立入口实际使用；共享 Reader 继续保留 |


### 首次盘点的改进重点

- 已有数据读取和研究结果取回可直接复用。异步 start/get、S3 进度/归档、持仓盈亏/历史成交分别对应独立意图，保留各自合同。
- 优先按意图复用已有事实、合格固定视图、Job 或工件。失败或过期须保留限制，刷新、付费研究和保存各按用户授权触发。指引来自原 Server Instructions、工具参数与方法返回的 evidence_workflow。
- 本次生产工具均可沿 Worker 或原领域服务追到 Owner。兼容路径按实际需求核实调用者；同步 `analyze_position` 暂保留、非阻断维护，独立 PoC02 仅在明确消费者及共享 Reader 依赖后按需评估；`export_research_evaluations` 的完整私有输出另由评测 Owner 评估。现阶段保留全部入口。

## 历史五层能力复用补充（2026-10-30）

五层职责、14份Skill逐项矩阵、研究融合与最小Gap统一见[统一投资决策架构](v4.3/UNIFIED_INVESTMENT_DECISION_ARCHITECTURE.md)。本节仅索引原Owner，不新建Registry/Runtime。CODE表示源码可用，生产/研究证据分别列出；不因主分支合入而升级策略资格。

| 能力/业务层 | 原Owner及入口 | 成熟度与复用限制 |
|---|---|---|
| 个人AV × LEAN离线历史回测 | [prepare](../research_backtest/prepare.py)、[原生转换/账本](../research_backtest/native_data.py)、[隔离运行](../research_backtest/run.py)、[独立复算](../research_backtest/verify.py)、[资格汇总](../research_backtest/report.py)；来源/使用见[能力合同](v4.3/AV_LEAN_RESEARCH_INFRA.md) | 五ETF3598日研究设施PASS，严格分红金额/支付日结算PARTIAL；只消费冻结文件、不复制AV HTTP/Key客户端或调用生产Owner。严格请求启动前拒绝，默认模式不得替代；[核心](../tests/test_research_backtest_core.py)、[拒绝](../tests/test_research_backtest_review_guards.py)、[隔离](../tests/test_research_backtest_isolation.py)。不是全市场PIT/退市覆盖或实盘资格 |
| S8 Astar 双顶做空策略（USDT 永续隔离候选） | [原信号复用](../backend/services/action/s2_astar.py)、[观察与合格私域宿主共用的整点输入、全覆盖信号及独立授权只读核验](../backend/services/action/s2_observation.py)、[执行关态的原生凭证、保护与资金检查](../backend/services/action/s2_closed_review.py)、[作用域与恢复](../backend/services/action/s2_execution.py)、[私域运行与独立放行](../backend/services/action/s2_manual_host.py)、[离线接线](../backend/services/action/s2_runtime.py)、[USD-M 适配候选](../backend/services/action/brokers/binance_s2_execution.py)、[Owner 事实合同](v4.4/S8_S2_OWNER_FACTS.md)、[发布条件](v4.4/S8_S2_ASTAR.md)、[R05 单笔风险处置](../backend/services/action/s2_incident.py)、[独立公开行情](../scripts/s2_market_guard.py)、[保护回读与外部平仓只读核对（保留未决和资金锁）](../backend/services/action/s2_protection_review.py)、[R07 已授权单案风险核销及迟到反证](../backend/services/action/s2_protection_case.py)、[R07 已核单案已实现净额与双侧可用核对](../backend/services/action/s2_realized_bridge.py)、[私人告警出口](../backend/services/action/s2_telegram.py)、[R07 通知去重、真实风险核对和量化简报](../backend/services/action/s2_owner_notice.py)、[同户划转角色 GET 核验](../scripts/s2_cash_check.py)、[资金原生回执和下一步复核](../backend/services/action/s2_wallet_roll.py) | 4.4 牵头，复用 M6 本金、Earn 资金锁和 AuditLog；新风险默认关闭，账户个案批准、模式、额度和执行端验收各自独立。无注册写入、生产任务或公共工具。 |
| S8 M6 BTCUSDT 现货执行候选 | [精确数量](../backend/services/action/spot_sizing.py)、[原订单账本适配](../backend/services/action/spot_order_execution.py)、[Binance 专用适配](../backend/services/action/brokers/binance_spot_execution.py)、[免迁移精确载荷合同](v4.4/S8_M6_SPOT_EXECUTION_CANDIDATE.md#round-03-pm-发布兼容最小差量) | 默认关闭的未注册候选；隔离测试，订单审批和恢复由原 OrderManager 消费。4.1 实际分配凭据/现役只读输入、4.3 Policy 风险证据、4.0/4.5 引用兼容及 PM 高风险集成仍需审核。无生产运行、无自动申赎、无实盘授权。 |
| 正式政策L1 | 原[philosophy](../backend/services/philosophy_service.py)/[discipline](../backend/services/discipline_service.py)/[config](../app/discipline/config.py)；[历史 Markdown](../knowledge_base/README.md) 仅供独立读回；P1候选[investment_policy](../backend/services/investment_policy) | 两份私人Markdown内容已批准；[P1](v4.3/INVESTMENT_POLICY_P1.md)提供派生/不可变Bundle/只读PolicyService/迁移探针，[P2](v4.3/INVESTMENT_POLICY_P2.md)以原runtime/consumers接入Web/Allocation/纪律/PEER及可选只读MCP；无生效政策时投资分析不回退旧规则。历史 ACTIVE v2 见[独立审批与发布收据](https://github.com/song-buaa/WealthPilot/issues/121)；无默认值冒充新版政策；[P3-B](v4.3/INVESTMENT_POLICY_P3B.md)复用同三表补正式Publisher/审批安装收据/版本回滚及隔离副本DDL，生产发布状态见同一审批事项；[R1共库受限连接](../backend/services/investment_policy/colocated.py)复用原共享契约及authorizer，生产Schema/备份与外键资格仍按独立收据判定 |
| 八股战略目标修订（候选） | 原[Policy parser](../backend/services/investment_policy/parser.py)、[发行人 Owner](../backend/services/instruments/issuers.py)、[B3 hierarchy](../backend/services/investment_policy/allocation_hierarchy.py) | 原 PolicyReference、八股目标、历史冻结哈希与独立内容审批状态。采用现有 [Policy 发布合同](v4.3/INVESTMENT_POLICY_P3B.md#八股战略目标修订)。 |
| Policy 配置与快速发布（开发候选） | 原 PolicyStore、Publisher 与发行人 Owner；[本地CLI和首次安装](v4.3/POLICY_FAST_RELEASE_P1.md) | 冻结配置、继承原风险、历史原字节回放及独立签名后原子发布。动态美国股票 ETF 由原受保护清单准入，4.1 穿透独立。生产安装探针接线待专项验收。 |
| Policy Fast Release v1.1（开发候选） | 同一 PolicyStore、原签名和发布事务。[统一入口](v4.3/POLICY_FAST_RELEASE_P1.md#v11-单次批准与正文修订) | L1 沿 P1。L2 支持理念、非执行说明、§6.1 既有发行人阈值，以及受控的人工资金管理正文 (§5.1 / §5.3 / §7.2 第 3 项)。受控加密货币及黄金空头方向修订走独立 L3 候选，具体工具、杠杆、预算及交易仍待个案批准。候选字节及批准凭据分别冻结。生产可信操作员接线待验收。 |
| BTC L2 治理补充（候选） | 原 Policy parser、Publisher、PolicyReference 与 P1；[BTC 子合同](v4.3/INVESTMENT_POLICY_P3B.md#btc-l2-治理补充) | 新数据资格及合并敞口按合成证据验证。原实盘 BTC 诊断沿用冻结 Owner，策略、合格账户范围及正式发布另行验收。 |
| 政策Schema显式安装（本地候选） | [schema_install](../backend/services/investment_policy/schema_install.py)、[CLI](../scripts/install_policy_schema.py)，原shared_sqlite仍为身份Owner | 三表九trigger、单事务、原子Owner指纹切换与显式向前恢复；[测试](../tests/test_policy_schema_install.py)、[一次连续上线Runbook](v4.3/POLICY_SCHEMA_INSTALL_RUNBOOK.md)。不由启动/部署/PolicyService自动执行，不创建Bundle/激活，不控制生产进程。用户报告5571087的LEGACY部署及18工具通过；本轮只验证隔离副本，生产安装未执行 |
| 共享证据L2 | [U1](../app/asset_views.py)、[Portfolio](../backend/services/portfolio_service.py)、[Evidence](../backend/services/market_data/evidence.py)、[SEC](../research_v2/sec_disclosures.py)、[Repository](../research_v2/repository.py) | CODE/限定历史运行证据；复用身份、币种、来源时点及质量；共享目标池版本引用仍PROPOSED |
| 可复用分析L3 | [SkillsLoader](../backend/skills/loader.py)、[Tool Layer](../backend/graph/tools.py)、[AllocationService](../backend/services/allocation_service.py)、[financial_research](../backend/services/market_data/financial_research.py) | 14份定义，本轮Loader发现13项；action-planner YAML失败但Web直连服务保留。方法/计算可复用，不把technical signals称为S1/S2策略 |
| 综合判断L4 | [原PEER](../backend/services/decision_service_v3.py)、[Expressing](../backend/agents/expressing_agent.py)、[Reviewing](../backend/agents/reviewing_agent.py)、[Output Policy](../backend/services/market_data/output_policy.py) | CODE/既有单标组合链路；池内公司与配置两种排序及统一冲突解释为TARGET，不投票或累加相关因子 |
| E1及复核L2/L3/L5 | [investment_thesis](../backend/services/investment_thesis)、[MCP研究桥接](../pocs/chatgpt_skills/investment_thesis.py) | 核心真人保存/提醒历史验收；PR #59已发布并通过首次水位实测，水位后真实自然新事件PENDING；验收时AUTO_SCAN=OFF，本轮未复测生产；partial/敞口UNKNOWN不升级，历史不覆盖 |
| 授权执行与复盘L5 | [ActionPlanner](../backend/services/action/action_planner.py)、[RiskEngine](../backend/services/action/risk_engine.py)、[OrderManager](../backend/services/action/order_manager.py)、[Batch](../backend/services/execution_batch/service.py)、[BrokerAdapter](../backend/services/action/brokers/base.py)、[历史域](../backend/services/portfolio_history) | 原实现/限定路径历史验收；建议→具体人工授权→原交易门→成交证据。无新策略执行资格；原当前收益不是TWR |
| S1/S2及成熟ETF研究 | 仓外冻结S1-C0、S2-F1、S2-G1报告/hash见[研究矩阵](v4.3/UNIFIED_INVESTMENT_DECISION_ARCHITECTURE.md#6-策略融合与成熟度清单) | RESEARCH_ONLY；S1/S2自研已结项不晋升，SPMO产品关注/政策采纳不等于自研动量上线或具体交易许可 |
| S3-A公司池研究 / S4候选 | [S3计算](../backend/services/market_data/quality_valuation.py)、[冻结适配](../backend/services/quality_valuation_research.py)，复用原财务/Evidence；[内部CLI](../scripts/s3_quality_valuation.py) | S3-A已集成Research Only；S3-B已集成；S3-D已由PR #77集成，以[真实池适配](../backend/services/s3_pool_research.py)与[显式采集](../backend/services/s3_pool_capture.py)复用原AV/SEC/Evidence；内部CLI pool/recalculate提供同点原始日线/拆股资格、可追溯研发参数与原门禁排序，冻结/复算不获得交易或完整企业评价资格；S3-C Research Only源码通过[薄适配](../backend/services/s3_method_research.py)和[方法适用性](../backend/services/market_data/method_applicability.py)复用原计算，金融保险/类别适配缺桥不误算、不可比公司留卡且不降格；原SEC Owner统一时钟上界并限定直接目标类别EPS，注册证券列表不等于普通股类别；真实来源验收以交付收据为准。S3-B沿同一Owner补充US GAAP瞬时/YTD证据与有限非金融企业正向质量规则，逐项解除/保留blocker、平均权益期间ROE，ROIC/正常化仍UNKNOWN；四底线、原五年盈利情景、分档/并列/敏感性（v1.1独立八项完整性门禁）、冻结读回及独立复算；见[S3-A](v4.3/S3_A_IMPLEMENTATION.md)。一期新增可选[MCP池比较](../pocs/chatgpt_skills/company_pool.py)及原invoke_skill薄入口；只在显式私人归档配置时启用，原Worker/收据和S3引擎复用，来源/时钟/公式不变；2026-11-01 PM按原冻结标准确认`WEALTHPILOT_S3_V1_RELEASED`，生产`0ce2e392e9e76f43802d749788a1ed3a9c311848`；真实ChatGPT start→get→read六公司6/6保留，AAPL/NVDA两家合格可比，冻结工件独立读取`verified=true`，详见[S3一期结项](v4.3/S3_A_IMPLEMENTATION.md#一期正式结项2026-11-01)。保持Research Only，不使用持仓、不授予订单、交易或正式组合配置权限；GOOG/MSFT/META/TSLA财务缺口与长期研究假设校准为非阻断维护项，不代表完整DCF或策略验收；S4仍TARGET |

该阶段拟新增公共契约只补目标池版本、PolicyRef、共享证据/方法引用与综合/执行关联，扩原Agent/Analysis/E1/交易Owner；其中PolicyRef及消费者一致性已有P2本地候选；目标池/跨策略综合及E1正式持久化引用仍待后续。测试入口沿本索引原条目，候选不冒称生产业务验收。

> 2026-10-22：4.1 RELEASED，B0/U0/U1/U2/D1/B2/B3及国金已生产交付；运行观察与真实数据覆盖不自动视为完整。生产代码及验收见[4.1结项](releases/v4.1.md)。本索引只维护复用入口，流程由[治理文档](PROJECT_GOVERNANCE.md#registry-维护检查)维护。

任务先读 [AGENTS](../AGENTS.md)、[当前架构](ARCHITECTURE_CURRENT.md) 和[治理工作流](PROJECT_GOVERNANCE.md#9-标准开发流程与风险分级)，再按条目检索代码与测试。状态“已有”只证明仓库存在实现；生产验收及数据质量单列。API 前缀以 [main.py](../backend/main.py) 挂载为准。

| 能力 / 业务边界 | 当前实现状态 | 权威代码入口 | 现有接口或工具 | 复用建议 | 测试入口 | 已知限制 |
|---|---|---|---|---|---|---|
| 合格可投资分母纯投影（4.5 A-min） | A-min本地候选，未接生产入口 | [原Portfolio/Wealth投影](../backend/services/investable_assets.py)、[U1合同](U1_IMPLEMENTATION.md#44-a-min合格分母纯投影本地候选) | 内部纯函数，无新API/MCP/DDL | 同一冻结U1视图及hash；用途、养老金链接、覆盖与来源重新验证；不减整笔贷款 | [定向测试](../tests/test_investable_assets.py) | 缺原Owner scope evidence保持UNKNOWN；不装配PolicySession、不生成配置差距/订单 |
| 资产与负债：完整财富含手工资产/负债及投资汇总 | 已有 | [wealth_service](../backend/services/wealth_service.py)、[WealthItem / WealthSnapshot](../app/models.py) | [wealth API](../backend/api/wealth.py)：`/api/wealth/summary`、items；`get_wealth_overview` / `get_manual_wealth_items` | 投资部分调用 Portfolio；沿用 included / already-accounted 去重 | [wealth tests](../tests/test_wealth_service.py)、[财富刷新 E2E](../frontend/tests/e2e/wealth-refresh.spec.ts) | 养老金仅金额级去重，未建立持仓身份映射；Web summary 写聚合快照，MCP 不可直接调用 |
| 投资账户及持仓：本地投资事实及账户归属 | 已有 | [PortfolioService](../backend/services/portfolio_service.py)、[Position / Portfolio](../app/models.py)、[analyzer](../app/analyzer.py) | [portfolio API](../backend/api/portfolio.py)：`/api/portfolio/summary`、positions；`get_investment_details` | 沿用 portfolio / broker / account / source 归属，不把 ticker 当跨账户主键 | [同步归属回归](../tests/test_portfolio_sync_corrections.py)、[一致性 E2E](../frontend/tests/e2e/wealth-portfolio-consistency.spec.ts) | 本地持仓是上次成功同步/导入结果；MCP opaque account_ref 是存储分组，不是实时账户盘点 |
| 现金与多币种：展示现金和执行预算分开 | 已有 | [IBKR adapter](../backend/services/action/brokers/ibkr.py)、[IBKRPortfolioAdapter](../backend/services/broker_sync/snowball/adapter.py)、[FXService](../app/fx_service.py)、[预算计算器](../backend/services/execution_batch/calculator.py) | `get_account_info` / `get_cash_snapshot`；Portfolio 与财富读取 | IBKR 逐币种 CashBalance → 原同步 CASH 行；预算复用原币 cash ledger；Tiger 同次同步持久化逐币种 CASH，读取不再追加现金虚拟行 | [IBKR cash sync](../backend/services/broker_sync/tests/test_ibkr_cash_sync.py)、[native cash](../backend/services/action/tests/test_ibkr_native_cash.py)、[batch calculator](../tests/test_execution_batch_calculator.py) | 排除 BASE 重复汇总；不把 AvailableFunds/BuyingPower 当可支出原币现金。U0 缺源拒绝发布并保留 last-good；已确认零/负现金保留。FX TTL/实际日期/fallback/unknown 见原 FXService，未知非零估值不按 1:1 换算；CNH 使用同一 Provider 的 v2/BI 同日 USD 交叉报价，见 [CNH 回归](../tests/test_cnh_fx.py)，不与 CNY 合并 |
| 投资组合分析与配置 | 已有 | [AllocationService](../backend/services/allocation_service.py)、[PEER 编排](../backend/services/decision_service_v3.py)、[分类权威](../backend/services/instruments/classification.py) | [allocation API](../backend/api/allocation.py)、[decision API](../backend/api/decision.py)；`review_portfolio` | 复用配置快照/偏离和原专业结论；分类沿用 canonical evidence | [分类测试](../tests/test_asset_classification.py)、[分析适配测试](../tests/test_analysis_skills.py)、[Offline M5](../scripts/m5_e2e_18_cases.py) | 投资持仓分母不等于完整财富；默认目标不是确认的个人偏好；未知分类单列 |
| ACTIVE五类配置差距（4.5 B2） | 候选，未部署 | 原[Wealth Owner](../backend/services/wealth_service.py)、[A-min](../backend/services/investable_assets.py)、[AllocationService](../backend/services/allocation_service.py)、原PolicySession/消费者 | 原`GET /api/allocation/snapshot`及政策/组合页 | 只读原U1，原Policy唯一目标；Owner用途/覆盖凭据与全部持仓同冻结，UNKNOWN不补默认 | [B2真实内部链隔离测试](../tests/test_b2_allocation.py)、原U1/B1/Policy回归 | 原始事实/用途/外部覆盖缺失仍409；不自动同步、风险穿透或交易；[合同/发布条件](U1_IMPLEMENTATION.md#44-b2-owner凭据与active配置接线) |
| ACTIVE分层配置差距（4.5 B3） | 候选，未部署 | [原AllocationService](../backend/services/allocation_service.py)及[政策分层投影](../backend/services/investment_policy/allocation_hierarchy.py) | 原Allocation GET及政策/组合页 | 同一D、快照和ACTIVE政策，一级、八桶、有限ETF产品诊断 | [隔离端到端](../tests/test_b3_allocation.py)与原政策浏览器回归 | 未分桶维持PARTIAL/UNKNOWN，不含ETF穿透或交易；[B3合同](U1_IMPLEMENTATION.md#44-b3-active分层配置差距) |
| 发行人及 ETF 穿透（4.5 C） | Draft 候选 | [发行人 owner](../backend/services/instruments/issuers.py)、[C 纯计算](../backend/services/investment_policy/concentration.py) | 原 Allocation GET 与 Web | A-min、原 U1、B3 分类与固定 ACTIVE 政策；只读下限及有证上界 | [C Oracle](../tests/test_c_concentration.py) | [证据、时效及 D 合同](U1_IMPLEMENTATION.md#44-c-发行人及-etf-穿透内核)；[ETF Owner 更新](v4.3/ETF_EVIDENCE_REFRESH.md)覆盖 SPY、QQQ、SPMO 与 VOO 观察；观察与正式风险资格独立，无事件或交易授权 |
| 单标专业分析 / 研究 / 知识 | 已有 | [Planning](../backend/agents/planning_agent.py)、[Executing](../backend/agents/executing_agent.py)、[Expressing](../backend/agents/expressing_agent.py)、[Reviewing](../backend/agents/reviewing_agent.py)、[Skills loader](../backend/skills/loader.py) | decision SSE；`start_position_analysis` / `get_position_analysis_result`（同步兼容见 [MCP 清单](#mcp-工具清单)）；[内部 Skills](../skills) | 原 invoke_skill / PEER 专业链路，MCP 只传历史及整理结果；不复制决策引擎 | [analysis tests](../tests/test_analysis_skills.py)、[Offline M5](../scripts/m5_e2e_18_cases.py) | 缺研究/行情/原则索引可 partial；不得将 fallback 当实盘投资依据。内部 Skills 与对外 MCP 不同层 |
| 历史交易与收益（4.1 数据事实 / 4.7 收益消费） | B2已交付，真实覆盖仍需补源 | [Portfolio历史域](../backend/services/portfolio_history)、[当前表现](../decision_engine/llm_engine.py) | `/api/portfolio/trade-history`、`get_trade_history`；原`analyze_performance`保留 | execution/实际费用/覆盖证据与移动平均成本复用原历史服务；当前持仓表现分开 | [B2金样](../tests/test_b2_history.py)、[安全回归](../tests/test_b2_review_regressions.py) | 缺期初/成交/费用/分红/历史FX时完整收益/HPR/年化保持未知；无全组合TWR/MWR，不覆盖Position成本或订单Owner |
| 交易预填及 Web 确认 | 已有；新入口首次真实成交未验收 | [trade_link](../pocs/chatgpt_skills/trade_link.py)、[link_handoff](../backend/services/execution_batch/link_handoff.py)、[Action](../frontend/src/pages/Action.tsx)、[确认弹窗](../frontend/src/components/ConfirmOrderDialog.tsx) | `prepare_trade_confirmation_link`；action trade-link preview / execution-batch trade-link APIs | 普通单标走原草稿/策略；IB01 预算变体复用 Typed Intent / Batch 和原 Web 编辑/确认体验 | [trade link tests](../tests/test_trade_link.py)、[IB01 tests](../tests/test_ib01_trade_link.py)、[trade-link E2E](../frontend/tests/e2e/trade-link.spec.ts) | URL 不写库/不连接券商；进入 Web 后主动操作才报价/落库；预填/预览不等于交易授权；报价/费用缺失保持阻断 |
| IBKR / Tiger 交易适配与风控 | 已有，范围各自受限 | [BrokerAdapter](../backend/services/action/brokers/base.py)、[IBKR](../backend/services/action/brokers/ibkr.py)、[Tiger](../backend/services/action/brokers/tiger.py)、[RiskEngine](../backend/services/action/risk_engine.py) | [action API](../backend/api/action.py)、[batch API](../backend/api/execution_batch.py) | 始终经过原 OrderManager；Batch 额外资金/合约/费用/确认哈希校验；不可用风险确认绕过执行安全门 | [IBKR adapter tests](../backend/services/action/tests/test_ibkr_adapter.py)、[batch service tests](../tests/test_execution_batch_service.py) | 默认只读及实盘开关关闭；普通 US/HK 与可信 LSEETF/USD/SMART Batch 路由不可互相冒充；不自动扩大支持市场 |
| 订单状态及成交 / 批次状态 | 已有轮询与关联回写；U2 已合入的实现增加原 poller 成交消费，详见下节 | [OrderPoller](../backend/services/action/order_poller.py)、[OrderManager](../backend/services/action/order_manager.py)、[ExecutionBatchService](../backend/services/execution_batch/service.py) | `/api/action/orders`、`/{order_id}?refresh=true`；batch refresh / reconcile | 复用 OrderRecord 状态机、累计成交量及关联 Leg/Batch 更新；查询带 refresh 会持久化状态，不能当只读 MCP 工具 | [OrderManager tests](../backend/services/action/tests/test_order_manager.py)、[batch service tests](../tests/test_execution_batch_service.py) | 轮询状态不是 Portfolio 快照；超时/unknown 不盲重提；U2 已合入的实现新增不刷券商的只读 trade/sync 查询 |
| 持仓同步（包括 IBKR 原币现金） | 已有手动及定时；U0 增加跨连接认领和发布 fence | [broker_sync API](../backend/api/broker_sync.py)、[SnowballSyncService](../backend/services/broker_sync/snowball/sync_service.py)、[PositionUpsertService](../backend/services/broker_sync/position_upsert_service.py)、[repository](../backend/services/broker_sync/repository.py) | `/api/broker-sync/trigger`、status；[main lifespan](../backend/main.py) 定时任务 | IBKR 复用历史 snowball 通道及 source_channel=ibkr；统一 SyncExecutor，按 Portfolio/broker/account/source 认领及原子发布；空/部分/重复输入保留 last-good，避免另建同步/现金库 | [cash sync](../backend/services/broker_sync/tests/test_ibkr_cash_sync.py)、[upsert tests](../backend/services/broker_sync/tests/test_position_upsert_service.py)、[sync status](../backend/services/broker_sync/tests/test_sync_status_api.py) | trigger 响应是任务提交，不是成功；IBKR 与 Snowball 标识历史兼容，不能另增 ibkr 通道造成重复。券商只读同步仍会写本地/生产数据库，须授权 |
| MCP 工具协议 | 按实际配置注册 | [Server](../pocs/chatgpt_skills/server.py)、[Worker](../pocs/chatgpt_skills/worker.py)、[Reader](../pocs/chatgpt_skills/reader.py) | [MCP 工具清单](#mcp-工具清单) | 原业务权限及隔离 | [协议回归](../pocs/chatgpt_skills/test_protocol.py) | 注册清单与生产启用证据分别核对 |

新增能力前须填写“候选 owner → 已检索入口/测试 → 缺口 → 最小扩展 → 权限/验收”。本索引未列出某项能力不等于仓库没有实现，应继续检索。消费、技术形态等专属设计保持原 owner，不能因本索引不是完整目录而另建体系。

消费账单 Gmail 采集 P1 复用现有消费 Source Adapter 和文件 SHA-256，增加[只读本地采集 CLI](../backend/scripts/collect_gmail_statements.py)。操作入口、隔离边界和真实验收见 [P1 报告](CONSUMPTION_GMAIL_COLLECTOR_P1.md)。

消费账单 Gmail 入库 P2 复用原 ImportBatch、Raw、EconomicEvent、退款匹配、分类与 Analytics owner。新增 [沙箱同步 CLI](../backend/scripts/ingest_gmail_statements.py) 与 [P2 验收报告](CONSUMPTION_GMAIL_INGEST_P2.md)，建行仍等待直发验收及摘要差异确认。

4.8 微信零钱候选复用原 Gmail 同步、09:00 调度及四个消费 MCP 工具。个人导出的 XLSX 在认证发件人、账户资料、交易号和汇总校验后按资金来源入库。[隔离验收及集成方案](CONSUMPTION_WECHAT_WALLET_ACCEPTANCE.md)记录真实证据、账户启用和回滚边界。

4.8 固定房租复用现有手工消费、分类、银行来源关联、后端调度和消费 MCP 工具。[固定房租隔离验收](CONSUMPTION_FIXED_RENT_ACCEPTANCE.md)与微信零钱作为同一集成候选，正式配置和迁移按后续授权启用。

消费账单 P3/P4 复用原后端 APScheduler 与现有私有 ChatGPT Skills MCP，通过同一 [同步服务](../backend/services/consumption/gmail_sync.py) 调度和显式触发。读工具沿用消费 Analytics 和候选队列。[P3/P4 验收与运行边界](CONSUMPTION_GMAIL_P3_P4.md)。

建行信用卡 [PDF Adapter](../backend/services/consumption/adapters/ccb_credit_card_pdf.py) 和原 EML Adapter 输出同一 ParsedStatement。Gmail 保留直发 MIME、消息 ID 和原件哈希。跨格式按周期及带真实重数的完整事实比较。建行自动入库须显式启用并通过原件和对账质量门。生产复用共享库身份、离线迁移与消费写表白名单。[建行双格式专项验收](CONSUMPTION_CCB_DUAL_FORMAT_ACCEPTANCE.md)。

### B0 已合入的复用更新

交易提交、状态与同步的权威入口沿用上表。B0 在 [OrderManager](../backend/services/action/order_manager.py) 增加 `create_order_review` / durable `place_order` / `apply_broker_observation`；在原 [Batch service](../backend/services/execution_batch/service.py) 增加 `review_remaining`，保留已提交腿。原 [IBKR adapter](../backend/services/action/brokers/ibkr.py) 的 `recover_order` / `find_order_by_ref` 使用新鲜账户过滤证据。原 sync Repository/Upsert 和现有两个 MCP reader 统一 Portfolio/run/账户作用域；LSE 身份沿用既有 trusted instruments。

复用时必须显式提交准备事务、传当前 owner/授权和确认参数，不绕过 Review/hash/epoch/TTL/WhatIf/人工风险确认。UNKNOWN/NOT_FOUND 不补单，缺 owner 的历史记录先核实；未订正的 LSE 身份冲突阻断同步。新 Schema 的字段/索引理由与兼容规则见 [Runbook](B0_PRODUCTION_RUNBOOK.md)，故障注入及原 Web 场景入口见 [实现说明](B0_IMPLEMENTATION.md#5-可重放隔离验收入口)。B0 已合入且用户确认已部署；历史开发文档不能作为本轮生产实测；B0 不包含成交后同步消费者或 real MCP 订单工具，U2 已合入的实现见下节；B0本身不承担历史收益；B2条件归因及覆盖限制见下节。

PR #21 定向修复仍使用上述 owner：`existing_submission` 复用发送 key/参数校验，观察归并锁后重读，`review_remaining` 在外部计算后进行版本/linked/事实 CAS；迁移对计划内及应用后的目标碰撞均拒绝。正式回归映射见[评审回归](B0_IMPLEMENTATION.md#pr-21-定向评审回归)，不新增业务服务或 Schema。


### U0 可复用合同（已合入）

[原 Executor](../backend/services/restricted_sync.py) 统一完整/restricted/manual/cron，原 [Repository](../backend/services/broker_sync/repository.py) 提供 durable scope claim、过期 fence、完整性与重复校验、FX 预取、原子发布/失败状态；[Upsert](../backend/services/broker_sync/position_upsert_service.py) 不在写事务内联网。各券商仍负责实际来源覆盖和完整性证据。状态 API 原字段兼容，新增 last_successful_run_id/data_quality；内部 token 不对外返回。手动 all 的未配置源留下失败尝试，不阻断已配置源。

U1 可复用 run id/last-good、来源/时间/币种/FX/质量，不得把单源 run id 当跨源一致 snapshot_id。U2 复用同 owner 执行和发布；U2 已补同事务成交进度、事务外认领、水位覆盖、补扫与退避（下节）。仍禁止从订单事务直接调用会 commit 的 synchronize。

PR #22 修复：Tiger 原 SDK 账户逐条核验、真实 SDK 纯现金合同；Upsert 对旧现金/导入/API 碰撞阻断，不自动认领。已核实同笔现金走原离线迁移工具的显式 cash_owner 映射与整行 CAS，生产核对另行授权；没有新 Schema 或现金服务。回归见[定向安全测试](../tests/test_u0_review_regressions.py)。

正式回归：[U0 安全测试](../tests/test_u0_sync_safety.py)、[U0 迁移演练](../tests/test_u0_schema_migration.py)，以及原 cash/upsert/restricted/readonly/browser 测试。迁移、证据及运行待验边界见 [U0 实现说明](U0_IMPLEMENTATION.md)。U0本身没有新增MCP工具、固定视图payload、收益计算、公司映射或QMT接入；后续批次能力见下节。


### U1 分析前准备与固定视图（已合入）

权威入口：[原同步上的 prepare](../backend/services/asset_analysis.py)、[固定视图合同](../app/asset_views.py)、[原只读 worker](../pocs/chatgpt_skills/worker.py)、[原 PEER 适配](../pocs/chatgpt_skills/analysis.py)。账户刷新和 publish 仍由原 SyncExecutor/Repository/Upsert/FX 负责；金额与手工/养老金去重仍由原 Portfolio/Wealth 计算。复用 WealthSnapshot 的 ID，新增 nullable request/payload 及请求唯一索引；不建账户/持仓/任务表。

接口：受保护 `/api/asset-analysis/prepare`、requests 状态、views 固定读取与评估；原 Wealth/Portfolio/MCP 读取和专业分析可传 snapshot_id。显式启用 `--prepare-config` 后才多注册一个非纯只读 `prepare_asset_analysis`，原读取入口权限不变；未提供 ID 的原读取不自动同步。Issuer 证据在原 [instruments 域](../backend/services/instruments/issuers.py)，U1 初始确认理想双市场身份，D1 扩展见下节，未知不猜测，保留成员明细。

测试入口：[任务/隔离/PEER](../tests/test_u1_asset_views.py)、[API 权限](../tests/test_u1_api.py)、[Schema](../tests/test_u1_schema.py)、[MCP loopback](../pocs/chatgpt_skills/test_u1_protocol.py)、[Web](../frontend/tests/e2e/asset-view.spec.ts)。限制：源时间缺失仍披露；临时副本清理后，固定视图仍能返回已存事实及可算的条件情景，不能重跑需要原数据库副本的专业分析；原财富与投资/Allocation 分母不同；不含 U2 成交、B2 历史收益或 QMT。详细合同与发布影响见 [实现说明](U1_IMPLEMENTATION.md)。

PR #24 修复仍复用原 owner：Run context 的原子发布指纹用于复用及冻结后核对，旧证据不足不反向补造；原 PEER 最终输出重核时效，Web 使用最终质量；失败尝试时间/脱敏原因与 last-good 分开。安全回归见 [review regressions](../tests/test_u1_review_regressions.py)，不新增服务、表或迁移。

### U2 成交驱动同步与查询（已合入）

- 权威入口：[原 OrderManager](../backend/services/action/order_manager.py) 原子记录成交进度、[原 poller](../backend/services/action/order_poller.py) 事务外调用原 [Executor](../backend/services/restricted_sync.py)、[Repository](../backend/services/broker_sync/repository.py) 完成 Run claim/fence/持仓发布及覆盖水位。IBKR/snowball 与 Tiger Owner 映射不另建账户通道。
- 复用/限制：[fill_sync](../app/fill_sync.py) 记录原订单累计量和已发布 snapshot 的差量证明，不手工改现金或成本；缺基线、原始券商持仓/现金时间水位、实际成交时间、净零往返、实际费用未知/币种不一致和缓存滞后保持未证实，不用抓取时间替代。实际成交状态不因同步失败改变，进程恢复沿原 poller/lease，不自动重放订单。
- PR #25 修复：原 JSON 分离有界资产刷新（4 次成功发布）和未验证覆盖；Tiger 缺少当前适配器证据时明确 UNSUPPORTED/UNKNOWN；新事实/显式刷新或证据能力版本可恢复。已验证历史覆盖保留，当前发布用官方 checkpoint 增量核验，真实回退和冲突仍降级。回归见 [review regressions](../tests/test_u2_review_regressions.py)，无新增 Schema、服务或事实表。
- 查询：[trade_status](../app/trade_status.py)、`GET /api/action/trade-and-sync-status`、`get_trade_and_sync_status` MCP 默认不联网/不写库；仅显式 Binance `account_sync.earn.refresh_quote=true` 允许只读 APR 请求（待专业验收）。默认八个只读工具；显式 prepare 为第九工具，原七工具合同不变。订单 ID/批次/标的过滤，只读当前 Portfolio，原始账户/SDK 不返回。
- U1：新冻结视图含待覆盖 issue，旧 ID/payload 不改；不把 SYNCED 与数据实时性或精确调仓授权混同。
- Schema：一列 `order_records.fill_sync_json TEXT NULL`，零索引/零新表；原 stage u2 迁移/receipt/Digest，见 [U2 实现与发布输入](U2_IMPLEMENTATION.md)。
- 测试：[故障/并发/覆盖](../tests/test_u2_fill_sync.py)、[迁移](../tests/test_u2_schema.py)、[MCP](../pocs/chatgpt_skills/test_protocol.py)、[U1 浏览器](../frontend/tests/e2e/asset-view.spec.ts)。无生产/真实交易验收，本批不含完整历史账本或 B2/B3/QMT。


### 国金人工持仓与自动市场估值（已生产启用）

- 4.1 Owner：[人工管理服务](../backend/services/broker_sync/guojin/manual_management.py)、[受保护 MCP 合同](../pocs/chatgpt_skills/guojin_manual.py)。复用原国金账户及持仓、快照、经济事实和幂等回执；实际成交与资金交收分开，校准不生成成交。已确认人工权威后原生入口拒绝覆盖。
- 通过预览、用户逐字确认及提交维护；原行情及 FX 服务、Backend 每日18:10 重估，缺证保留 Last-good，确认时钟与行情和 FX 时钟分别留证。受控重估已验收，首次自然调度待回读。原始历史和4.7收益资格保留。
- 现役国金旧11:45/17:30 GUI 调度已停用；旧配置、原始文件、历史证据与恢复能力保留。[#293](https://github.com/song-buaa/WealthPilot/pull/293)

### 国金原生持仓来源（历史兼容，生产 GUI 已退出）

- 能力/Owner：[原 GuojinSyncService](../backend/services/broker_sync/guojin/sync_service.py)、[Adapter](../backend/services/broker_sync/guojin/adapter.py)、[默认三文件及有证停采解析](../backend/services/broker_sync/guojin/native_exports.py)，复用原 Executor/Repository/Upsert/FX/Portfolio/Wealth/MCP。旧 MiniQMT HTTP 来源退出；无 Schema 新增。
- 入口：原 broker-sync trigger/status；[原脚本](../backend/scripts/guojin_sync_e2e.py) 默认仅校验，显式发布仍经原 Executor/严格共享契约。文件原由既有 GUI 操作生成；曾启用午间11:45及收盘后17:30双窗口/按需编排，复用 [Guojin CLI](../backend/scripts/guojin_daily_sync.py) 和原 Mini 定时机制，候选先验再原子 ready、同批次恢复，v2 仅更新有证事实，港股通具名双零行可清除当前投影，缺行仍保留。深港通可按私有清仓证据停采；金额双上限WARNING不平账。真实worker/候选及受控发布系历史验收，双次任务在#293人工权威生效后已停用，见[结项记录](releases/v4.1.md)。
- 复用：沪港通/深港通底层身份独立，原聚合/issuer 投影合并敞口；CNY 估值和成本，HKD 报价独立证据；旧汇总/截图按显式归属和 CAS 处理，失败不发布。
- 测试：[隔离安全回归](../tests/test_guojin_native_sync.py)、原 restricted/U0 与 [浏览器](../frontend/tests/e2e/guojin-native.spec.ts)。
- 限制：HK 文件无账户号或估值时间，必须依赖私有 GUI 来源收据；mtime 不作报价时间，未知仍 partial；生产同步已有独立验收记录，来源未知时间和完整性不因D1或结项升级。只验证过已提供的原生版本；表头/市场代码变化拒绝发布，不宽松猜测。[完整来源/启用合同](GUOJIN_NATIVE_SYNC.md)。

### D1 当前资产质量（已合入）

- 发行主体 owner：[issuers](../backend/services/instruments/issuers.py)，LI_AUTO / MEITUAN / PDD_HOLDINGS 按证据映射；给出已知中国公司直持风险金额/投资分母、未映射金额及独立成员。基金不穿透，economic_region 不等同注册地或上市地。
- 分类 owner：[原 classifier](../backend/services/instruments/classification.py) / [verified 数据](../backend/services/instruments/verified_classifications.py)，修正 Tiger QQQ、LI、PDD 的 STK 载体；未来正常同步更新投影，不回写旧视图或猜未知证券。
- 时间/资格 owner：[原 capture](../pocs/chatgpt_skills/asset_view.py) / [public_view](../app/asset_views.py)，复用原 Run/FX 时间。A/B/C 分级按相关 symbol 和 analysis_scope 给出具体 blockers；原 bool 对应 C，原交易门不变。[原市场模块](../backend/services/execution_plan/market_hours.py)用本地 session 库识别近期收盘、开市、过期或未知。
- 手工核对 owner：[WealthService](../backend/services/wealth_service.py)，保留主/副表及养老金金额去重，按 value_as_of 提醒并返回原更新入口；无自动贷款余额或养老金关联订正。
- 接口/测试：原 prepare、固定 view、MCP/PEER request 可选 analysis_scope，无新工具/写权限。[D1 合成回归](../tests/test_d1_asset_quality.py)、[固定视图浏览器](../frontend/tests/e2e/asset-view.spec.ts)；[合同及限制](D1_IMPLEMENTATION.md)。零 Schema 迁移；D1已生产交付，来源不提供的时间、真实手工余额和养老关联仍可能partial，按原入口提示人工核实；见[结项边界](releases/v4.1.md)。

### 4.1 日常数据有效性（发布候选）

- [原 U1 资格](../app/asset_views.py)继续区分描述性分析、估算规划及精确规划。有金额的手工事实由用户维护，旧日期可显示，缺失金额及养老金关联仍独立核验。普通规划用最近成功券商观察，未知原生时点、未知完整性、失败后沿用 Last-good 均保留披露。已知发布冲突、成交待同步和真实数据错误仍单独处理。
- [原 FXService](../app/fx_service.py)复用现役后端调度（每日北京时间 08:00）的正式发布表。当前估算及资金与订单风险判断均只读同一私有版本，有效日报全天可用。源缺报/漏跑保留上次有效值、实际日期和失败状态。历史报价及固定历史视图沿用历史合同。一次性初始化需在发布时由 Owner 验收，见 [D1 运维边界](D1_IMPLEMENTATION.md#日常使用与每日汇率发布候选)。
- 新的受控 U1 捕获后可复用 [现有 QuoteService](../backend/services/market_data/quote_service.py) 的一个有界批次。冻结数量乘合格市场报价和一致币种 FX，单列参考市值，原券商原始估值、原生时点、交易共识及历史视图保持可对账。市场参考值目前进入已有投资明细及 Allocation 的估算分母。使用同币种原币事实的当前 Wealth/Portfolio 投影可复用同一份日 FX，历史收益采用原已存口径。
- 普通估算无法证明正式分母、精确证券风险或执行资格；没有新增 MCP 工具、Schema 或 Web 界面变更。[隔离验证](../tests/test_data_management_quality.py)。

### B2 历史事实与收益（已合入）

- Owner：[原 Portfolio 域历史事实/算法](../backend/services/portfolio_history)，复用原 IBKR list_execution_details、Position/Run/订单 Owner、FXService、U1 frozen_input；原当前持仓收益算法不改。
- 来源：显式私有 IBKR Flex XML / 单 Trades 节 CSV EXECUTION；近期 Gateway 永远不冒充完整历史。稳定 execution 身份幂等，费用缺失/异币、历史缺口、修正/Owner 冲突 fail closed，不从持仓反推历史。Tiger/国金原生历史报表待真实样例/权限核实。
- 近期 IBKR 同步沿原定时/按需 Run 读取同一账户的逐笔执行及实际佣金，库存维持 `snowball`，B2 维持 `ibkr`。成交查询与持久化回执分别记录，预期成交冲突经 savepoint 回滚，原 FX、归属及 fence 错误继续阻断整次发布。Activity 配置就绪时共用此入口滚动回查，单列覆盖、失败及外汇兑换排除回执。可选 Trade Confirmation 在该账户近期确有差额且 Activity 尚未覆盖时单日补查，拥有独立 Run 回执。详见 [IBKR 近期同步合同](B2_IMPLEMENTATION.md)。
- IBKR 单账户另由[日界采集](../backend/services/broker_sync/snowball/midnight.py)在北京时间 00:00 复用原 Run 认领和发布，瞬时失败最多重试两次。22:00 原采集继续负责 Flex，[临时失败补查](../backend/services/broker_sync/snowball/flex_retry.py)仅重试失败报表，每隔 10 分钟最多补查 3 次。零点后观察按实际时钟标作参考，缺完整资金或有效时钟时保留原收益资格限制。00:10 冻结按原时钟运行。
- 查询：原 MCP 新增 get_trade_history（只读），Web /api/portfolio/trade-history 和 PEER historical_attribution；按 Portfolio 与已证实账户隔离、返回不透明引用，不接受 raw account_id/Portfolio/导入/刷新/force。固定 ID 使用旧冻结库，不读新导入。
- 复用/限制：系统唯一历史收益法为 long-only 移动加权，与券商原口径对账；不覆盖成本、订单或财富。精确归因/HPR/年化的完整性门限及两表必要性见 [B2](B2_IMPLEMENTATION.md)。不新增任务/订单状态机、现金总账或全组合 TWR/MWR。
- 覆盖/日期：沿原 evidence_json 校验 v2 报表与独立期初附件，纯日期按来源时区整日处理，FX 采用已证实业务/结算日；共同归因截止与旧收盘价时间分离，缺证保持未知，无新增 Schema。合同见 [B2 第 7 节](B2_IMPLEMENTATION.md#7-pr-29-定向修复后的覆盖日期与截止合同)。
- 测试：[PR29 安全回归](../tests/test_b2_review_regressions.py)、[金样及隔离](../tests/test_b2_history.py)、[原视图/PEER/API](../tests/test_b2_frozen_and_api.py)、[原迁移](../tests/test_b2_schema.py)、[协议](../pocs/chatgpt_skills/test_protocol.py)。生产真实历史补源/对账 NOT_RUN，不因本地或 CI 通过标真实历史完整。

### B3 交易体验与产品证据（已交付）

- Owner：原 [link handoff/API](../backend/api/execution_batch.py)、[ConfirmOrderDialog](../frontend/src/components/ConfirmOrderDialog.tsx)；原请求完整参数/Portfolio精确恢复，最终人工操作顺序调用原confirm/submit，报价、版本、资金、WhatIf、风险及B0幂等保持原权威。U2状态在原弹窗展示。
- 产品证据：[instruments/tradability](../backend/services/instruments/tradability.py)及原IBKR/Tiger Adapter只读合约能力；新MCP `get_instrument_tradability`。复用原prepare的受保护loopback bridge查询产品，不触发prepare/同步/交易；未配bridge时原RO worker仅给存储身份及UNKNOWN。
- 三态合同：缺账户级肯定证据UNKNOWN；产品明确禁止买入可NO；当前SDK的肯定合约/WhatIf不授予YES。账户、证券身份、时区、来源、未知费用及实际验收边界见 [B3](B3_IMPLEMENTATION.md)。零Schema/依赖/新服务。
- 测试：[B3隔离](../tests/test_b3_trade_experience.py)、原trade-link浏览器及MCP协议。B3已生产交付；账户/证券权限与费用证据依具体查询判断，不以Mock或合约存在冒充账户可买。

### 4.2 单标决策：早期证据门槛与实现

沿原 PEER 增加 [证据 Skill](../skills/wp-assess-position-evidence/SKILL.md)（原13项基础上第14项）；[evidence](../backend/services/market_data/evidence.py)负责统一来源/时间、冲突与L1-L4，[output_policy](../backend/services/market_data/output_policy.py)负责原Expressing输出限制。原 [KlineProvider](../backend/services/execution_plan/kline_provider.py) 与 [technical_evidence](../backend/services/market_data/technical_evidence.py)提供可复算日周线，不替换Pattern治理或交易价格/数量Owner。测试：[证据回归](../tests/test_v42_evidence.py)。PR #39 已合并；用户报告已部署，首轮真实投研未通过；实施证据见[4.2记录](V42_IMPLEMENTATION.md)。

4.2阶段目标及情景复用原 [AllocationService](../backend/services/allocation_service.py)，纯计算合同见[allocation_scenarios](../backend/services/allocation_scenarios.py)，回归见[情景金样](../tests/test_v42_scenarios.py)。请求携带未核验版本假设；[服务端目标配置](../backend/services/stage_targets.py)提供候选/受控激活/期限/组合隔离，[本地CLI](../scripts/stage_targets.py)不对外暴露写能力；仅显式配置的有效确认记录进入L3必要条件，不写正式纪律或资产表；单标与组合读取同一固定视图，回款保留投资分母/还贷缩小分母分别计算。

4.2结构化ExitPlan/七层报告由[原PEER组合函数](../backend/services/position_analysis.py)复用上述证据/配置owner；[原Research Repository](../research_v2/repository.py)仅投影事实来源，不以叙事KPI/入库时间充当源事实。原Web/SSE/MCP接口返回可选exitPlan，L4关闭，不连交易准备。测试见[三标/资格/边界](../tests/test_v42_exit_plan.py)，报告及生产待验收见[4.2记录](V42_IMPLEMENTATION.md)。

PR #39 收口：[账户候选](../backend/services/exit_candidates.py)无需手填scenario_legs，复用原计算Owner形成分阶段账户/去向/被动集中比较；[专业解释投影](../backend/services/market_data/output_policy.py)保留原模型引用型定性推论，多入口最终重核。原AV补OCF/CapEx/FCF及字段级期间/披露/估值/抓取时钟；[Web快照适配](../backend/services/snapshot_chat.py)复用U1冻结库及原PEER隔离执行。正式目标未激活、真实三标仍待验收；完成矩阵及CI见[4.2记录](V42_IMPLEMENTATION.md)。


2026-10-23 最小修复：[原 AV adapter](../backend/services/market_data/av_fundamentals_service.py) 独立端点/缓存/时钟，保留收入来源冲突及零 CapEx 阻断；[原 symbol Owner](../backend/utils/symbol.py) 的 position_market_symbol 优先 canonical identity；[原输出 policy](../backend/services/market_data/output_policy.py) 负责技术定性主题、同次候选恢复及无敏感内容诊断，Reviewer 区分新旧合同。未新增 Provider、投研引擎或写权限。脱敏真实来源回归见[冻结夹具](../tests/fixtures/v42_real_research/README.md)及[定向测试](../tests/test_v42_real_research.py)；修复待合并/部署后复验，不宣称三标已通过。

2026-10-27 L1证据链候选：原AV resolver统一Worker/Fundamentals/Kline/Research变量与安全诊断；原证据Owner按字段隔离估值冲突、显式逐季度关联官方披露，并按日/周独立提供L1引用，L3仍需完整证据。官方时钟关联须独立服务端原文核验，卡片自报URL/日期/匹配值不授信；默认无核验owner不补钟。原Research投影区分抓取/入库时钟并有界优选候选；Web/Explain按周期重核。无新引擎或写权限；[实现/源合同及运行待验项](V42_IMPLEMENTATION.md#l1证据链p0p1修复2026-10-27开发候选)，[新增回归](../tests/test_v42_evidence_quality.py)。

### 生成模型配置与 API 兼容（工程候选）

原 PEER/意图/研报/画像/草稿调用统一复用 [llm_config](../app/llm_config.py)，不另建投研引擎或改变业务 owner。Sol medium（可 high）/Luna none 或 low；旧 GPT-4.1 仅显式 legacy profile，API 错误不切换。严格提取仍用原 Responses schema，其余保留 Chat；Embedding/专用搜索单列。入口矩阵、24 次真实 A/B、性能代价、ARM 锁依赖及未验收项见[升级记录](GPT6_MODEL_UPGRADE.md)，专项见[SDK/资格回归](../tests/test_gpt6_models.py)。

MCP 模型配置仅由原 [BusinessClient](../pocs/chatgpt_skills/server.py)/[worker](../pocs/chatgpt_skills/worker.py) 的非交易白名单转发，策略在首个业务导入前固定；更改需重启获授权 worker。原 Key 与 broker/只读开关隔离不变。


GPT-6 发布前观测候选：原统一请求 owner 加入 [安全元数据](../app/llm_observation.py)，原 PEER/线程/worker 用匿名 analysis_run_id 汇总阶段、实际型号、Usage、SDK 重试和版本化参考费用；原 SSE/MCP/Explain 通道传递，隐私抑制和最终证据/交易 owner 不变。无 Schema/日志服务/模型路由扩展。字段、UNKNOWN、SDK 部署交接见[升级记录](GPT6_MODEL_UPGRADE.md#发布前最小观测收口2026-10-23待合并候选)，专项见[观测回归](../tests/test_llm_observation.py)。PR #42已合并，用户报告38c3faf部署PASS，真实三标仍BLOCKED；不把metadata当业务验收。验收专用[入口](../scripts/v42_peer_acceptance.py)复用原PEER，使用[发送前预算](../app/llm_acceptance.py)的同一私有并发账本，不改此事后观测owner。LI一次性显式复验复用同一账本/锁/累计上限，v1兼容、v2受控扩展且损坏拒绝，不新建预算；[复验回归](../tests/test_v42_li_retest.py)。未知网络/收费路径拒绝，源条件和固定视图方案见[4.2记录](V42_IMPLEMENTATION.md#最终真实验收阻断定点收口2026-10-23独立-pr-候选)，[专项回归](../tests/test_v42_acceptance_budget.py)不替代真实调用。

正常 MCP 错误诊断复用 [server](../pocs/chatgpt_skills/server.py)、[Worker](../pocs/chatgpt_skills/worker.py) 与[原只读事件入口](../pocs/poc02_wealth_mcp/server.py)，[闭合投影](../pocs/chatgpt_skills/diagnostics.py)只传匿名 ID、阶段、协议/业务状态、耗时和有证据的模型调用统计；未知为 UNKNOWN。无新工具/数据库/业务计算/付费调用，原 L1–L4/人工交易权限不变。专项见[正常 MCP 协议回归](../pocs/chatgpt_skills/test_v42_protocol.py)；部署与真实验证仍待单独授权，见[4.2说明](V42_IMPLEMENTATION.md#正常-mcp-单标错误诊断2026-10-27待合并候选)。

正常ChatGPT单标长研究：原[server](../pocs/chatgpt_skills/server.py)的`start_position_analysis` / `get_position_analysis_result`复用原只读Worker/PEER/AnalysisResult与安全观测；[PositionJobs](../pocs/chatgpt_skills/position_jobs.py)拥有L1任务准入和持久收据，[私有文件IO](../pocs/chatgpt_skills/position_store.py)先提交完整过滤结果再提交完成状态。显式私有目录、配额、保留期下，客户端ID跨进程幂等，旧scope兼容；中断、过期不自动重跑。v2 Job返回版本化report及完整工件身份，不泄露路径。S3继续使用原进程内登记和冻结格式，无数据库、模型、Provider或交易权限变化。测试见[登记](../tests/test_position_jobs.py)、[隔离HTTP/Worker](../pocs/chatgpt_skills/test_v42_protocol.py)；合同及生产待验收边界见[方案C](V42_IMPLEMENTATION.md#l1-异步结果持久交付方案-c2026-11-05开发候选)。

S3 P1科技覆盖开发候选沿[原SEC与S3 Owner](v4.3/S3_P1_US_TECH_COVERAGE.md)适配META同目标分段附件链接、表内GAAP标题及MSFT美元同格EPS；多注册证券有界补采直接类别原件。真实冻结回归不改变估值公式、质量门槛或上线资格；GOOG完整TTM/类别方法及TSLA图片Q4仍UNKNOWN，不强行排名。

### E1 人工投资假设、复核与本地待办发现

S5 是 4.2 企业投资逻辑与事件复核的业务名称，技术合同沿用 E1。重要单标判断和 4.5 组合决定按需读历史，可执行验收见[日常消费及验收](v4.3/E1_B31_RESEARCH_SAVE.md#s5-日常消费与验收42)。

Owner：WP [investment_thesis](../backend/services/investment_thesis/service.py)；[store/types](../backend/services/investment_thesis/store.py)、[CLI](../backend/services/investment_thesis/cli.py) 实现显式私人研究库、不可覆盖版本/差异、支持/反对claim、原PEER结果副本与Review持久化。[纯敞口](../backend/services/investment_thesis/exposure.py) 复用U1/发行人和已核阶段目标，缺证未知、ETF不穿透；不维护第二套账户或风险规则。

原MCP显式配置E1库时增加 Thesis/Review [两项只读查询](../pocs/chatgpt_skills/investment_thesis.py)；N1候选再增加一项只读待复核任务查询。独立研究写开关另增加预览/确认保存两项。无配置原工具不变；原业务库/Worker边界不变，没有券商/订单或新的模型。B0/B1/B2/B3/N1不作为独立产品版本。B1实现和合成端到端测试见 [4.3开发记录](v4.3/E1_B1_IMPLEMENTATION.md)。

E1-B2 已用三种真实公开事件完成私人 CLI 记录/版本/Review/本地只读 MCP 重启读回；三份实际原 PEER 报告均 partial，经 CLI 导入仍为未认证副本，不代表买入资格或线上 E1 可用。未定期限的逾期状态保留 UNKNOWN；实际边界、最小修复与测试见 [B2 本地验证](v4.3/E1_B2_VALIDATION.md)。

B3-1新增 [ResearchBridge](../backend/services/investment_thesis/bridge.py) 与原 [MCP适配](../pocs/chatgpt_skills/investment_thesis.py) 的可选预览/明确确认研究保存。显式E1私人库+独立写开关才注册；默认原工具/业务权限不变。复用原store事务、CAS/幂等和Review降级，不调用Provider/同步/订单。日常用法、令牌过期/重启及客户端确认责任见 [B3-1记录](v4.3/E1_B31_RESEARCH_SAVE.md)；测试见 [确认/原子性](../tests/test_e1_save_bridge.py) 和 [独立MCP协议](../pocs/chatgpt_skills/test_e1_save_protocol.py)。

E1-I1已于2026-10-29完成私人ChatGPT线上真人预览确认保存、只读回查和MCP受控重启后持久化读回；实际工具为原13项加E1四项。该验收不升级PEER partial、真实敞口或交易资格，也不免除每条记录的当次确认。发布计划与边界见 [I1集成记录](v4.3/E1_I1_INTEGRATION.md)。

B3-2本地候选新增 [ReviewMonitorStore](../backend/services/investment_thesis/monitoring.py) 和 [手动CLI](../backend/services/investment_thesis/monitoring_cli.py)：显式迁移同一私人E1库后，绑定当前Thesis revision及已完成Review的复核时间/正式事件条件，生成确定性去重的待办收据。冻结SEC fixture验证发行人、发布时间/可知时间、原件哈希及同一经济事件去重；版本推进、关闭、取消、未来/身份不明事件不触发。扫描不运行PEER/Provider，不写Thesis/Review，不通知或交易。生产调度OFF、主动通知`NOT_WIRED`；测试见 [B3-2回归](../tests/test_e1_b32_monitoring.py)，启用边界见 [B3-2记录](v4.3/E1_B32_REVIEW_MONITORING.md)。

PM Review后的单PR、Mac Mini安装、E1 v1→v2迁移、到期实测与最小SEC/通知路径统一见 [E1最终发布计划](v4.3/E1_FINAL_RELEASE_AND_ACCEPTANCE.md)。该计划不代表生产授权，初始自动扫描继续OFF。

N1已发布 [有界SEC自然扫描](../backend/services/investment_thesis/natural_scan.py)：只处理显式opt-in monitor，首次水位不回放，复用原SEC身份/原件核验，源失败隔离且不冒充无事件；schema v2不变。`get_due_investment_reviews`只读返回稳定event key和有界分页，提供at-least-once提醒去重输入，不改变任务或研究记录。PR #59时钟修复已发布：保留真实`fetched_at`，仅以SEC acceptance/known clock判断未来信息。2026-10-29验收收据记录运行SHA `4e4fdb4ea0831eb079cf96518f91d4397e326e05`、SEC实际读取及首次水位通过、跨进程无重复任务；原18项工具、E1 v2及既有canonical记录不变。Scheduled task私人连接与TEST ONLY提醒此前已通过，但水位后真实自然新事件仍待观察，状态为`E1_CORE_RELEASED_N1_NOTIFICATION_PASS_NATURAL_NEW_EVENT_PENDING`，不是`E1_RELEASED`；验收时`AUTO_SCAN=OFF`、WealthPilot通知`NOT_WIRED`，临时monitor已取消，本轮未连接生产复测。当前证据边界见[统一映射](v4.3/UNIFIED_INVESTMENT_DECISION_ARCHITECTURE.md#7-生产证据与现状差异)；测试见 [N1回归](../tests/test_e1_n1_natural_review.py)，历史发布计划见 [N1记录](v4.3/E1_N1_NATURAL_REVIEW.md)。

### 4.2 单标决策：早期质量修正记录

三级财务来源 V2 候选由原 AV、SEC、Evidence 和 Financial Research Owner 实施。美国本土发行人当前研究使用 AV 结构化记录、SEC 结构化核验与按需原件。当前观察、官方财务事实、严格 PIT 分开。L1 已接入当前合同，4.5 S3 新来源消费待独立复验，详见[三级来源合同](V42_US_FINANCIAL_SOURCES.md#三级财务来源-v2)。

复用原 [SEC/披露 Owner](../research_v2/sec_disclosures.py)、[表格解析](../research_v2/official_disclosures.py)、[周期证据](../backend/services/market_data/technical_evidence.py)及 [Skill 工具](../backend/graph/tools.py)。通用正式附件标题/断行字段可进入原 Evidence Registry；日周线按各自完整窗口校验，真实缺口给出日期；默认纪律与关键词信号不再声明个人纪律或已验证基本面 PASS。原风控数值、PEER 和交易权限不变。范围与未恢复项见[来源说明](V42_US_FINANCIAL_SOURCES.md#第一轮集中质量修正-p0)。HK 官方财报/半年度合同仍缺失，不将 AKShare 公司概况当作财务；生产实际 K 线缺口须取得原日期集再核验。

正常异步L1可靠性候选：原[PEER阶段回调](../backend/services/decision_service_v3.py)、[分析适配](../pocs/chatgpt_skills/analysis.py)、[一次性Worker](../pocs/chatgpt_skills/worker.py)/[父进程](../pocs/chatgpt_skills/server.py)共用[小型运行期限](../app/analysis_runtime.py)，SDK重试计入同一deadline；已有合格事实按原Evidence/Output Policy纯内存重核并复用确定性报告，模型失败可返回明确facts-only partial。无新队列/数据库/研究引擎/资格或交易权限，原E1与同步入口保留。机制、时间策略、事件计数与生产待验收见[原4.2记录](V42_IMPLEMENTATION.md#正常异步-l1-可靠性2026-10-29-开发候选)；专项见[可靠性回归](../tests/test_l1_reliability.py)和[真实Worker/IPC](../pocs/chatgpt_skills/test_v42_protocol.py)。

L1 Expressing有界上下文候选：原[投影Owner](../backend/services/market_data/l1_context.py)按财务/经营现金流、竞争反证、估值、技术事件、政策意图组织合格引用，源时钟/共享依赖精确去重；完整原Evidence和PR96工件不变。原Expressing按服务端研究标记使用专业解释JSON，Sol Medium总输出32768；输入约40000参考Token硬预检。原Output Policy/ACTIVE仍用完整Assessment重核，不能由pack授予资格。正文facts-only精简，阶段区分started/truncated与accepted_final；S3/E1/交易不变。[回归](../tests/test_l1_context_pack.py)；真实研究质量N/R，生产输入分段待证，见[范围与配置](V42_IMPLEMENTATION.md#l1-expressing-有界上下文与输出预算2026-11-06开发候选)。

P1研究内容候选：[原SEC表格/标准事实](../research_v2/sec_disclosures.py)补充明确营业利润、归母利润及每ADS/普通股稀释EPS；[原Evidence](../backend/services/market_data/evidence.py)单列历史可比事实，不改当前字段TTL或L2–L4。[财务研究纯投影](../backend/services/market_data/financial_research.py)复用原AV窗口/求和，按币种/口径/期间计算变化与有条件的静态估值，FX仍归原FXService。原[Output Policy](../backend/services/market_data/output_policy.py)用证据字段绑定渲染数字；[ExitPlan](../backend/services/position_analysis.py)增加研究性条件/比例/期限，不提供执行股数或权限。无新数据Owner、存储或Agent；合同及限制见[财务来源说明](V42_US_FINANCIAL_SOURCES.md#p1-专业研究扩展2026-10-29-开发中)，回归见[P1](../tests/test_p1_research_quality.py)。

P1.1定点修复仍复用上述原财务投影/SEC表格/Output Policy：同原文比较列优先且保留原值差异，精度不是任意容差；明确列币种及EPS分组变体、绑定诊断及普通排版支持。无新Owner/Provider/权限，见[原V42记录](V42_IMPLEMENTATION.md#p11-多披露比较与数字解释2026-10-29-开发候选)及[真实多来源回归](../tests/test_p1_1_research_quality.py)。

基础估值正向链 P1 本地候选仍由[SEC原 Owner](../research_v2/sec_disclosures.py)、[正式表格解析](../research_v2/official_disclosures.py)、[Evidence](../backend/services/market_data/evidence.py)和[financial_research](../backend/services/market_data/financial_research.py)共同完成：正式8-K/EX-99.1的GAAP稀释EPS以CompanyFacts年度/前季事实证明非日历Q4期间，原日线Evidence核验价格，原`build`确定性输出四季EPS、历史PE和盈利收益率。AAPL/NVDA真实原文禁网回归及开发侧冻结复算见[来源说明](V42_US_FINANCIAL_SOURCES.md)；不代表生产研究、内在价值或交易资格。

P2汽车经营指标候选沿原[SEC来源](../research_v2/sec_disclosures.py)、[官方表格语义](../research_v2/official_disclosures.py)、[Evidence Registry](../backend/services/market_data/evidence.py)和[financial_research](../backend/services/market_data/financial_research.py)运行，复用[Output Policy](../backend/services/market_data/output_policy.py)最终数字绑定；明确季度交付/汽车收入/车辆毛利率缺源即UNKNOWN，汽车收入/交付量只为近似。LI与XPEV真实完整SEC原文均覆盖离线来源资格回归；XPEV封面同一表格行分列的EX-99.1声明按精确附件身份识别。该回归不代表生产自动发现或真实PEER验收。口径与边界见[4.2实现记录](V42_IMPLEMENTATION.md)。

PR-A（原财务研究Owner最小扩展）：`backend/services/market_data/financial_research.py::build_valuation_inputs`提供正式资产负债/股份/ADS输入与UNKNOWN清单；复用原SEC/官方表格、Evidence和`build_quality`。输出`cash_less_disclosed_borrowings`为部分借款口径，非完整net_cash；加权股数不授予市值资格。原Output Policy同源重核与单位渲染不改变值或交易边界；验收见`tests/test_valuation_inputs.py`和`docs/V42_IMPLEMENTATION.md`的PR-A记录。

PR-B开发候选：原S3 Owner的`quality_valuation.foreign_ads_conditional_research`分派正盈利ADS五年收益及亏损发行人的有界经营恢复假设；均复用原Evidence/Financial Research，研究假设与历史事实分离，不进入domestic排序、正式公允价值或交易资格。显式`ResearchIntent.conditional_valuation`及普通长期研究意图均沿原PEER；后者仅在EPS、价格、FX、静态PE和同比均合格时生成标为系统参考敏感性的PDD类条件情景，来源或独立假设不足返回`HYPOTHESES_REQUIRED`及N/A。原Output Policy、ACTIVE最终再验证和MCP结果投影继续适用。LI当前股数/完整净现金与美团IFRS资格未闭合；见V42实现记录。

S3 META权益资格候选沿原[method_applicability](../backend/services/market_data/method_applicability.py)及[pool](../backend/services/s3_pool_research.py)复用P2.1已核验SEC notice，仅拒绝未桥接资本结构的五年回报，保留质量卡，不启用P2盈利模型。规则/公开原件随原归档冻结，未知/损坏不放行；源码、时钟、历史兼容及验收边界见[S3说明](v4.3/S3_A_IMPLEMENTATION.md#meta-已知资本结构资格修复2026-11-03-候选)。

S3 P2.2本地候选沿[原经营研究](../backend/services/s3_operating_research.py)与[原官方披露Owner](../research_v2/official_disclosures.py)增加限定官方IR上下文捕获资格、稀疏年度PE经营背景和#89空参数拒绝卡兼容；不提升为GAAP、不回填网页PIT、不改变生产默认方法。版本、测试、正常MCP仍需薄适配及发布准备边界见[P2实施记录](v4.3/S3_P2_OPERATING_RESEARCH.md#p22-本地证据与发布准备候选)。

S3 P3专业入口候选：原[公司池服务](../backend/services/s3_research_entry.py)与[既有MCP工具](../pocs/chatgpt_skills/company_pool.py)增加可选`request.method=standard|professional`，默认P1；[专业适配](../backend/services/s3_professional_research.py)绑定服务端已评审P2.2档案和新时点原Owner资格，三公司场景参数不改，META保护优先，变更/缺证不静默P1回退。原start/get/read、冻结与独立复算复用，无新工具/Runtime/数据库/交易权限。合同及分阶段发布证据见[P3记录](v4.3/S3_P2_OPERATING_RESEARCH.md#p3-专业研究产品接线候选)。

L1 v2 单标条件估值沿[原 4.2 研究准备](../backend/services/position_analysis.py)和[来源收据读取](../backend/services/market_data/l1_valuation.py)调用现有 S3 Binder。4.1 保持正式原件、时钟及来源资格责任，4.2 负责条件估值消费、终审和阅读输出。部署配置、降级及旧 Job 合同见[4.2 实施说明](V42_IMPLEMENTATION.md#117-l1-v2-估值来源与阅读合同)。

### L1 研究质量评测（v1.0）

[Research Evaluation](../backend/services/research_evaluation.py)复用PositionJobs/PositionStore自动登记受限原请求、Job/Artifact不可变引用及原生/Reader版本；追加式五维评分、反馈、人工自报复评与私有分页查询/导出。原[MCP适配](../pocs/chatgpt_skills/research_evaluation.py)四项工具不运行研究、不授予E1/交易权限。工程回传不等于真实ChatGPT发布闭环；[合同及边界](L1_RESEARCH_EVALUATION.md)，[回归](../tests/test_research_evaluation.py)。历史业务FAIL与>=8分硬目标不变。

### 组合评估 4.5 的 A–F 实施索引

下列阶段沿用历史编号与验收记录。现行 D 及 E/F 入口与历史候选状态分别按原发布证据核对。

#### 4.5 当前资产默认入口

C 风险、D 模拟、E 预览和 F 复核默认消费原 Allocation 的当前资产一致性读取，不要求先 prepare。D 所有路径共用同一基准；E 可通过服务端 `analysis_ref` 复用 D，在私有 Web 明确确认时归档已审阅事实；F 读取原决定档案并直接比较当前资产。原历史 U1、E1 决定及工具权限仍适用。参见 [当前及历史合同](ARCHITECTURE_CURRENT.md#45-当前资产组合分析与复核)和 [实际 MCP 协议验收](../pocs/chatgpt_skills/test_policy_protocol.py)。

#### D 多阶段组合模拟（原隔离验收）

- 场景 owner 继续为 `backend/services/allocation_scenarios.py`。原 `ScenarioLeg` 与单标消费保持兼容。D 通过 AllocationService 读取既有 U1、A-min 和同一 ACTIVE PolicyReference，按阶段复用 B3、C 及 ETF 观察投影。
- Web 使用 `POST /api/allocation/simulate-transition`，MCP 和 PEER 使用 `simulate_portfolio_transition`。阶段动作按明确结算假设处理，金额和费率使用 Decimal。示例与限制见 [当前架构的 D 合同](ARCHITECTURE_CURRENT.md#44-d-多阶段模拟候选)。
- 合成验收入口为 `tests/test_d_portfolio_transition.py`、MCP Policy 协议与 Web policy-boundary 测试。真实组合验收等待 A3。

#### E 组合风险和人工决定（原隔离验收）

- 原 E1 私有 Owner 承载组合风险与人工决定。使用 `investment_thesis/portfolio.py` 和 `portfolio_store.py` 区分组合对象、单标 Thesis 及 Review，复用私有 SQLite、ResearchBridge、幂等与不可变历史。
- Web `/api/allocation/governance`，MCP 组合预览/确认/待办及 PEER 只读待办共用后端。D 的完整原始依据和当期真实 B/C 分别冻结，检查点为计划。正式例外尚不可启用，F 隔离复核见下节。
- [组合治理合同与隔离迁移](ARCHITECTURE_CURRENT.md#44-e-组合人工治理隔离候选)。验收见 `tests/test_e_portfolio_governance.py`、MCP policy 协议及 Web policy-boundary。

#### F 实际执行复核（原隔离验收）

- [F 复核服务](../backend/services/investment_thesis/reconciliation.py) 复用 E 归档、已有 U1、Portfolio、Wealth、Trade History 和原 Trade/Sync，分别输出状态观察与执行证明。当前政策与风险继续由 B/C 权威计算。
- Web 组合复核及 MCP/PEER 原 `get_portfolio_review_followups` 扩展共用只读服务。测试用 [S0–S5 冻结闭环](../tests/test_f_portfolio_reconciliation.py)，生产启用和真实组合验收独立授权。

#### E/F 生产启用合同

- [启用合同与显式迁移](ARCHITECTURE_CURRENT.md#44-ef-最小生产启用合同) 复用现有私有访问、正式 ACTIVE/U1 及 E1 数据库。默认关闭，按读取、预览、私有 Web 人工确认分权。真实发布、迁移及启用由统一发布批次另行授权。

4.4 量化策略的 S3 Phase 1 沿用原公司池，提供政策范围相对估值与固定终点价格重估。边界、归档及显式选择合同见 [S3 relative value](v4.3/S3_RELATIVE_VALUE_CAPITAL_ALLOCATION.md).
S3 相对估值仅在新 Professional 父件中按 [逐件复核合同](v4.3/S3_RELATIVE_VALUE_CAPITAL_ALLOCATION.md#逐件复核与财季对齐) 核对 AAPL、MSFT、GOOG Class C 和 TSLA 的指定原件（TSLA 仍限 BOUNDED）。NVDA 新输入显式请求 4.1 同次财季证明，独立申报门保留。无新增 MCP 工具。

### 4.2：SEC 月度交付候选

复用 [SEC 原件解析](../research_v2/sec_disclosures.py)、[Evidence](../backend/services/market_data/evidence.py)和原 L1 v2 Context Pack。LI/XPEV 申报的独立月度总交付保留期间、车辆单位、来源及原件哈希；[冻结验证与 #92 去留](V42_PR92_CLOSEOUT.md)。

### 登记资产分母

原 [Portfolio/Wealth 冻结投影](../backend/services/investable_assets.py)共享于 [Allocation](../backend/services/allocation_service.py)、MCP 组合只读估算及集中度。资产统计的适用范围由已签发政策的分母语义决定，保留风险与资金资格。旧政策及历史冻结原件保持原合同。[U1 合同](U1_IMPLEMENTATION.md#登记资产分母按已生效政策选择) · [Fast Release L3 内容候选](v4.3/POLICY_FAST_RELEASE_P1.md#登记资产分母的-l3-内容候选)。

### MCP 通用市场报价

- `get_market_quote` 复用[市场数据 QuoteData 与缓存](../backend/services/market_data/schema.py)、[Tiger／富途／AV／Binance 只读报价适配](../backend/services/market_data/quote_service.py)及[现有 MCP worker](../pocs/chatgpt_skills/worker.py)，支持 1–20 个明确市场的标的、逐项失败和有界备用来源。普通报价和涨跌幅优先使用该工具。
- 默认使用证券常规时段，日期级收盘保留日期精度，BTCUSDT 以 USDT 报价并单列滚动 24 小时统计。按证据返回延迟、收盘、陈旧或未知时效，缓存命中保留原时间。没有合格来源时返回不可用，无 Seed 或实际交易资格。
- 不启动 PEER、资产同步、prepare 或交易，不创建持久资产视图。伦敦仅支持已核实的 IB01、CBU3 美元上市份额的 AV 原始已完成日收盘，与日 K 线共用来源，沿用原请求截止时间及 AV 节奏。最近收盘按 XLON 交易日复用；更早缓存标记陈旧。

- P0.1 使用经实际响应证明的 AV 15 分钟延迟报价与分钟线。日期级 Snapshot 保留日期精度，分钟线参考价标注为已完成 K 线收盘；港股在原快照失败时尝试 Tiger 原始 5 分钟参考价。按交易日历过滤半日市及非正常时段，行情授权与实时资格独立。
- 美股 `get_market_quote(session="current")` 通过原行情执行池，以单次短时只读 IBKR 历史会话读取最近可证实完成的原始 5 分钟成交 K 线。返回价格所属时段、查询时段及实际观测时点，报表没有精确延迟授权标签时保留未知。IBKR 未取到合格数据时，有界回退到现有 Alpha Vantage 15 分钟延迟、未复权的 5 分钟 K 线，保留供应商与失败原因。盘前以上一正式收盘为变动基准，盘后以当日正式收盘为基准。当前时段缺价时，正式收盘仅随 `last_regular_close` 单列。夜盘未接入。原正常时段报价与历史 K 线合同保持。
- `get_market_kline` 复用 [原 KlineProvider Registry](../backend/services/execution_plan/kline_provider.py) 的[行情读取配置](../backend/services/market_data/public_kline.py)。支持单证券最多 500 根，明确实际周期、价格口径、时区、日期范围及完成状态。可选 US 日线列出单独的 adjusted close，OHLC 仍是原始价格。显式区间的覆盖按可核验的交易日日历判定，无法确认完整性时仅报告已观察范围。不启动专业研究，不进入交易或严格 PIT 合同。
- `get_market_data` 一次选择一种金融数据类型。估值对比使用 `company_overview`；预测的财年和财季分别投影，收入与 EPS 分别保留样本数，预测默认取 UTC 查询日及之后最近财政期末，可按需读取已结束期或所有已提供期。财报和历史盈利默认每类最近 4 期，可指定年度或季度，上限 20。覆盖字段记录返回的实际期末、期数不足和逐期关键缺项。ETF 默认取 AV 原生有效权重降序前 20 项，上限 100；同权保持供应商顺序，无法排名的记录和全基金分布分别报告。缓存命中保留供应商原始抓取时间。目标价观测时点、ETF 成分生效日及净资产币种缺证时维持未知，来源观察不授予专业、PIT 或交易资格。简单金融数据问题可直接查询该工具。

### S3 Phase 2 跨资产研究

[原生资格阅读视图](../backend/services/s3_qualification_view.py) 仅通过同一私有归档中的内容地址补充 Professional 原件、固定终点及共同五年三层诊断，缺链退回原摘要，不附加估值资格。
历史风险由 [history.capture](../backend/services/s3_phase2/history.py) 按政策研究池调用已有日线，卡片单列尝试与覆盖，不影响估值比较。

仅在线 ACTIVE 跨资产研究通过一次内部请求复用 [常规行情 Worker](../pocs/chatgpt_skills/server.py) 的公开报价、缓存及原批次预算。研究侧不取得券商配置，历史读取和冻结重放不发起请求。报价是否可进入条件情景仍由 4.4 校验。

[ACTIVE 跨资产研究合同](v4.3/S3_PHASE2_CROSS_ASSET.md)沿原三个 S3 工具和私有归档，扩展显式 Phase 2 请求。生产、客户端和应用层验收分别记录。策略、政策和交易权限不变。

### S3 v1.1 签发历史研究

- 原 [公司池 MCP](../pocs/chatgpt_skills/company_pool.py) 增加显式 `request.method=v1.1`。原工具、默认路由及原工件兼容。仅签发八股历史范围，从同一私人归档按精确内容地址核实输入，沿 [签发模型](../backend/services/s3_v11/research.py) 返回 M/E 双轨、资格及限定原因。无 Provider、账户和交易调用。
- [固定终点价格重估和 D10](v4.3/S3_V11_SIGNED_RESEARCH.md) 仅验收签发冻结价格。GOOG/META Level 1 关闭。真实持有人分派仍为 UNKNOWN；[#176 已通过限定范围生产 MCP 验收](https://github.com/song-buaa/WealthPilot/pull/176#issuecomment-7310766412)，真实动态变价仍待验收。


### 投资辅助决策证据方法 v2.0

[正式签发原文](../backend/services/investment_policy/methods/investment_execution_timing.v2.0.md)由[原签发校验](../backend/services/investment_policy/execution_timing.py)按字节 SHA256 读取。此代码版本只选择 v2.0；生产现役以发布回执为准。[签发记录](INVESTMENT_DECISION_EVIDENCE_V2_0_RELEASE.md)保留 PO 批准原件、签发差量和历史指纹。4.4 为专业 Owner，4.5 复用原实现，PM7 协调公共合同和发布。

- 执行分析保持 `get_investment_policy_context(execution_timing=true)`。重大企业/行业事件使用 `scope=position, evidence_focus=event_risk`；FOMC、组合宏观或有实质关系的长期结构性风险用 `scope=portfolio, evidence_focus=macro_risk`。原 `execution_timing_method` 键承载同一方法及适用取证说明。与原 ACTIVE Policy 并列，方法查阅只读且不采集市场观察。
- `review_portfolio`、`start_position_analysis` 及兼容 `analyze_position` 可将相同可选字段传入原 request；仅附着在已授权的分析中。未提供时沿旧请求及幂等指纹。PEER/L1 使用按场景投影的短指引，优先保留必要证据。新报告保留当次方法，v1.0/v1.1 历史报告按原内容读取。
- 执行问题主动补适用 DD252/RS20、同窗复用收盘序列，按需查 CNN，保留总回报、PIT 与价格参考的区别。事件和宏观问题先核对官方事实，按需由 Chat 联网获取 Polymarket 或 CME FedWatch。缺定义、可比性或时效时正确降级。普通行情、持仓、余额和历史报告读取不附加方法取证。
- 复用 [MCP 协议](../pocs/chatgpt_skills/test_policy_protocol.py)和[定向回归](../tests/test_execution_timing_method.py)，生产真实跨 Chat 消费按 [#175](https://github.com/song-buaa/WealthPilot/pull/175) 验证。无新工具、Provider、调度或交易授权。

4.4 T2 [逐股资格投影与离线试点](v4.3/S3_RELATIVE_VALUE_CAPITAL_ALLOCATION.md)复用已有研究读回及经营模型。试点不具生产重签权限。

Mini 部署与共享库迁移的技术 Owner 为项目管理与共享库 Owner。现网覆盖以 [Mini 发布矩阵](../pocs/poc03_mac_mini/README.md#v2-受限生产发布覆盖) 的实际入口及生产回执为准。V2 开发验收与现场安装分别记录。


### 恒生银行中国余额维护

恒生中国复用汇丰香港的五分钟 Gmail 任务，通过私有配置匹配指定 Outlook 发件人、精确主题、认证通过的邮件及已核验短信模板。以已绑定 Portfolio、银行子账户和原币为准，采用短信内的交易后余额，分别记录银行业务时间、Gmail 到达时间和系统写入时间。原短信 HTTPS 接口已从候选移除。投资收益的正式账户范围及本金归集保持原合同。

月结单工具复用现有文件下载桥和确认流程。月结单覆盖的日期以内，后到短信不能更改结单余额。存在结单日之后、同账户有证的交易后余额时，保留较新的余额。支持范围以实际验证的结单版式和通知模板为准。验收分别记录真实结单及确认回执、iPhone 锁屏下收信、Gmail 采集和生产余额读回。

### 原生银行短信事件维护（#286 研发候选）

商业养老险明确归属缴费使用同一 [原生审计回执](../backend/services/portfolio_history/native_bank_binding.py) 的 PENSION_PREMIUM 确认锚点；现金须已有唯一合格原事实并有明确归属确认，退款绑定原缴费及剩余金额，原GUID幂等。现有资产明细与养老概览共享累计实缴保费参考，不新增MCP，现金价值/正式估值仍UNKNOWN；通用保险商户无保单身份时不自动归属。

复用现有短信采集主体和五分钟调度。候选只读导出经私有配置限定的银行短信，后端按账户绑定将确认基准及事实留存在现有财富审计回执中。合计资金及本金参考值由事件重放得出；总扣款、提醒、内部转入及旧事实不能误作本金变动。恒生既有维护逻辑负责跨邮件和短信的业务去重。已绑定的招行普通卡通过同一短信回执投影负债参考值。仅可核验的人民币消费通知增加参考欠款，唯一关联的已扣现金还款减少参考欠款；重放按原来源标识去重，同额不同标识不擅自合并。未证通知只供复核。正式消费及分类沿用正式账单，建行和独立贷款沿原口径。采集仍需逐户显式启用、绑定和确认基线。

4.1 在原五分钟短信任务中只读复用 4.8 已完成的招行普通卡邮件导入回执及原件。[账单比较](../backend/services/portfolio_history/native_card_statement.py)仅在原绑定、完整账期、逐笔归属、币种及总额一致后分项对比；多笔同额、只有入账日的还款、边界日与期后事项分别保留。私域原状态文件的 `card_review` 给出覆盖、差异状态及待核项。无新账期保持 `PENDING_NATURAL`，证据不合格时保留未核。无自动校准；如需修正，先核对截止与水位，再走已有人工基线确认，仅重放新边界之后的合格事实。暂停和恢复沿用原私有来源启停，回退代码保留原件及回执。4.11 取同一负债行和净资产，短信参考金额不构成正式消费、收入或投资本金。

招行绑定账户转账汇款通知须同时匹配扣款、余额和收款回执提示，作为付款账户的单腿事实沿原幂等及校准日切处理。消费用途、受益人到账和理财赎回分别取证。

- S8 USDT Flexible policy compatibility (repository candidate): `investment_policy/strategy_earn.py` defines the bounded Binance Simple Earn USDT Flexible scope for independently approved idle strategy budgets; original generic stablecoin yield remains denied. External content uses the exact standalone L3 transition; historical serialization and original L1 inheritance are retained. The policy itself grants no execution authorization. The separately approved, default-disabled [M6 Earn runtime](../backend/services/action/m6_earn_runtime.py) binds the active policy and dedicated account, keeps a distinct internal principal and checks actual Spot credit before the original order window can rebuild a BUY. TRIAL permits one manually advanced Earn round trip; AUTO admits the existing backend schedule. Cash, permission and natural-run acceptance require production evidence.

# S8 R3.9B M6 BTCUSDT 现货候选

状态为隔离候选，未注册到生产启动、公共 MCP、OrderPoller 或调度。生产代码的配置开关与单笔审批均默认关闭。原历史研究、模拟账本、M6策略和ACTIVE不变。

## 接线与证据

- 复用 #324 Decimal 下单差额计算；模拟入口继续要求 SIM 身份。现货入口额外需要 M6、月首 UTC 01:00–01:05、及时冻结的信号、当前 Policy 与正式分配凭据。卖出按最坏 BTC 费率预留。
- 原 OrderManager 中的私有 review、claim、dispatch、recover 使用原 AuditLog、OrderRecord、SymbolStrategy、所有权和 epoch、唯一提交键。先提交 UNKNOWN 再一次发送。重启仅按原客户订单号查询；部分成交、费用与累计数量使用 exact Decimal 字符串。复用原 submission_payload_json 和 fill_sync_json 精确字符串及唯一订单关联，累计进度由原成交账本求和，不新增数据库列，股票整数保持。
- 专用请求适配复用原 4.1 HTTPS CONNECT 与身份验证。GET只读入口公共白名单保持原样；专用写请求限定 BTCUSDT LIMIT GTC 与指定订单。量化 Key/Secret 仅在未来受权运行显式配置下加载。响应不确定、异常或限流先查；无自动重发。
- API 规格见 [Spot REST](https://developers.binance.com/en/docs/products/spot/rest-api)、[Trade](https://developers.binance.com/en/docs/catalog/core-trading-spot-trading/api/rest-api/trade)、[Account](https://developers.binance.com/en/docs/catalog/core-trading-spot-trading/api/rest-api/account)、[Filters](https://developers.binance.com/en/docs/products/spot/filters)。2026-12-23 查阅，测试仿真请求构造，不调用 testOrder 或真实接口。

## 余限与下一步

原只读账户/仓位/挂单的实际消费、Earn 到账与分配的正式凭据、Policy 当前组合分母及潜在敞口、真实 RiskEngine 及原审批客户端接线尚未完成授权验收。当前只支持传入经原 Owner 核验的证据对象，未自行读取真实账户。原 #317 尚未合并，因此不得以 Earn 金额视作可用现金；ACTIVE v10 仍需单独批准 Earn，闲置 USDT 不自动成为稳健投资。

后续高风险审核必须覆盖现有 reader/order poller/scheduler 的实际接线、监控与自动过窗撤单、真实承载账本和标准协议的精确小数投影、全部费用及余额勾稽、非标准订单状态和分页、策略级停止以及真实签名和账户权限的受权只读复验。在这些条件完成前不得启用运行时。停止时禁开新仓、原真实委托的核对和撤单由 Owner 独立授权；备份、迁移和恢复均须受控，不能用旧快照覆盖最新已知成交。当前无正式订单可撤。


## Round 02定向差量

订单确认后先保存交易所 orderId，再查询成交；后续按已绑定 orderId 查询、撤单。撤单前原账本原子预留唯一 newClientOrderId；原/新号、账户、交易对、方向、原数量/限价、实际交易所编号及撤单回执一致才接受。回执丢失或后续查询失败保留 reconciliation_pending，重启只查询原订单号；不重复撤单或下单。每页最多1000笔，按 orderId/fromId 连续分页，严格递增并去重，若成本、累计量、费用缺证拒绝结算。recover_due 私有入口供原调度将来按真实窗口调用，超过截止只处理已有委托，不补追。未注册调度。

新增 durable_claim_validator 将运行适配器绑定原账本及原审批摘要，send/cancel_send 原子消耗单次发送权，Policy版本变化、期限、资格缺失拒绝新增风险，查询原存量不依赖政策版本仍须账户绑定。create_runtime_adapter 默认闭合且只加载专用量化配置；假配置演练验证不可使用默认只读密钥。prepare_from_policy 复用现有 PolicySession/PolicyAssets 及 RiskEngine，新候选风险输入需完整、合格、同窗分母和BTC/现金敞口；在当前政策下无合格现金证明/超限拒绝。read_spot_order 私有精确回读避免旧整数投影。

实际4.1分配、现货结算来源与#317、实际组合PolicyAssets现金投影、4.5审批客户端及现有定时任务消费仍待原Owner接线和核准。本候选适配不是生产注册，不启用运行时、迁移、实际申赎或真实交易。合成Policy和假交易所不能代替实际授权。

## Round 02 最小执行接线

- `capture_spot_account` 直接消费 4.1 原 `BinanceSyncService._balances` 和原 BTCUSDT open-orders 读取。账户、余额、挂单、两个观察时钟、精确数量以同一摘要绑定至 `AllocationEvidence`；调用仅为私有只读入口，无同步或持久写入。资金分配仍需 Owner 独立提供原 `ExposureEvidence/StrategyBudgetEvidence`，未验证的 USDT（含 Earn、在途或其他所有权）不进入预算。
- `prepare_from_current_policy` 读取原 Allocation 权威快照（strategic=False），消费同一分母、`secondary.btc/cash` 精确资格和原 BTC funding diagnostic；再走原 RiskEngine、策略预览。无法分类的现金、缺少完整订单或策略预算、身份/金额/时钟不合格均拒绝，不修改原政策映射。普通现金上限及退出压力保持，Earn 独立。
- 原 OrderManager/AuditLog 增加私有精确确认入口，生产资格必须包含绑定审核、原资金证明的策略授权引用和独立确认记录；原策略暂停/组合或订单 epoch 改变时拒绝新发送。发送权仅在签名预检之后消耗，已尝试的 UNKNOWN 不自动重发。
- 原 OrderPoller 增加可选精确恢复回调；普通股票轮询跳过小数现货记录，隔离回调复用已有 recover_due，覆盖过窗撤单、迟到结算及重复恢复。当前启动和调度未注册回调，也未启用任何自动策略。现有公开股票订单协议及前端保持原合同；正式客户端接入需 4.0/4.5 核准。

离线验收用原 4.1 客户端仿真、原 PolicySession 测试发布、权威 Allocation 输出形状及临时 SQLite，覆盖余额/挂单读取、策略预算正反例、精确确认、暂停拒绝、sole send、旧股票轮询和原撤单恢复。合成信号、审批和账户不能作为实盘准入。

实际剩余：4.1/4.5 提供同一账户余额、挂单和策略资本归属/结算证明；4.3/4.5 核 ACTIVE v10 当前 BTC 中性预算和 1% 临时现金、极端退出是否能够承载实际资金计划；PO 单独批准明确策略预算、确认入口和真实执行范围。目前 `strategy_live_budget=NOT_AUTHORIZED`，无合格资金授权即保持拒绝。Earn 任何状态均不阻塞独立 Spot 研发。未来由 4.0 核精确小数读回与确认合同、PM 按正式版本实施受控部署和真实只读验收；本轮不接生产运行或触发真实/测试订单。

## Round 03 动态策略预算及月度计划（候选）

PO 12/24 正式决定仅 M6、同一指定账户全部合格可用 USDT、持续授权正式准入后才自动执行。此次在原精确执行及审计接口上增加 `m6_monthly`：以 R3.4 固定月份收盘和先前冻结规则形成未来自然信号，检查10个连续月末、冻结及执行时窗、用实际已到账本金及策略权益计算 G，负月减半、转空归零；使用原 `prepare_monthly_policy` → `prepare_from_current_policy` → `OrderManager` 私有候选。资本事件去重、冲突、在途及未来入金拒绝，收益、卖出回款、解冻不重复计本金。原非策略 BTC 不进入策略权益或卖出数量。

旧委托计划只在有效买入差额、全量身份及原政策风险资格下选择已确认占用本策略 USDT 的普通手工买单；不选其他资金、保护单、策略存量单。逐笔终态、完整成交、费用、解冻与更新余额均合格后才能重新准备。此计划及恢复门禁为确定性离线候选，不触发实际撤单。真实旧单执行授权、账户资本归属及持续授权合同仍须原 Owner 接入并确认。

12/24 实际生产只读检查：ACTIVE v10 保持 strategy_live_budget=NOT_AUTHORIZED，风险 UNKNOWN 且 POLICY_FULL_INVESTABLE_DENOMINATOR_UNVERIFIED；BTCUSDT 活动委托 COMPLETE，买单1条。现有 Mini 生产版本仍 28a247c5，当前候选未安装。未发生当期自然信号，历史11/30收盘诊断 MA10 下方，下一窗口2027-01-01 UTC 01:00–01:05。保留旧挂单。正式自动授权、调度注册、真实交易 Key 权限及生产发布需 PM/4.0/4.1/4.3/4.5 共同核准，不可凭本文件或合成审批启用。Earn 独立，禁止申赎或划转。

## Round 03 PM 发布兼容最小差量

现役共享库与 V2.1 发布门禁复用，不需要 Schema 变更。数量和已成交量直接从原不可变 claim 和 fill_sync_json 读回；策略进度从原策略订单逐条精确加总，不再维护重复 decimal 列。现役 ORM 两表及索引 DDL 与已发布版本字节相同，未生成迁移、真实订单或资金变更。原整数股票路径仍显式拒绝候选中 BTCUSDT 零整数占位订单，损坏载荷禁止退回股票路径。

12/24 PO 明确保留同一 Binance Key 已有合约权限供未来独立用途。M6 现货执行适配器继续只准入其 BTCUSDT Spot 路由；合约权限的存在不阻断 M6，也不授权 M6 使用合约、杠杆、Earn 或资金划转。无需用户调整 Key。隔离测试覆盖 Spot 鉴权在 enableFutures=true 时通过，以及合约、保证金和划转写入在 transport 前被拒绝。

### Round 03 PM 自动执行接线

独立可撤销授权、原 UTC 月末冻结、月初五分钟执行槽与已有订单恢复槽已接入原 Backend 生命周期；实际新订单必须经同一原生账户、精确策略自有BTC成交回执、已结算本金与余额桥、实际产品报价/过滤器、当前 Policy、独立授权审查和原持久 Claim。无有效自然信号、原授权关闭、窗口错过、未知风险或证据冲突均拒绝。原确认路径保留，策略自动收据独立区分，不伪造用户点击。未来已到账USDT使用现有官方GET及完整终页校验，以原 AuditLog 追加本金检查点；未识别流水或对账不闭合拒绝。旧指定普通买单仅在首次实际有效且政策合格买入预检之后允许撤单，一笔持久发送预留，终态及完整成交/费用复验、实际USDT解冻勾稽后重算。仅获批的BTCUSDT Spot路由；保留原Key的合约权限。所有新增状态复用原AuditLog及订单JSON，不作DB迁移。生产当前未启用；原ACTIVE v10的组合分母资格实际仍UNKNOWN，且第5.1节明示策略资金若与1%临时现金约束不兼容需正式政策审批。

12/24 PO 已明确批准由实际 ACTIVE v10 文本派生的通用独立现货策略政策修订，来源 SHA-256 `b26f480730a90b65b3fc4ddc8eea8e4d2c4c29804ec79b741406e8c5b63fec0d`，原文政策和哲学保持既有独立发布机制。兼容代码仅在正式 ACTIVE 的 `wp.policy.independent-spot.v1` 合同存在且实际组合缺证时提供独立账户资格；正式组合风险继续 UNKNOWN，既有已证违规/原硬保护阻止新增敞口，此例外不能自动产生任何独立策略授权。资金零重复统计；普通临时现金原限制保留，独立已批准策略资金另作现金约束归属；组合数据恢复资格后重新受原共享预算边界。PO审批记录 [#304](https://github.com/song-buaa/WealthPilot/issues/304#issuecomment-8016293618)。

### #24 R03 Revision 2 首次月检｜已空仓与资金待核分列

首日北京时间 08:00:10/25/40 尝试冻结一份，09:00–09:04 每分钟第 05、35 秒检查同一机会，09:05 截止。08:10 和 09:10 为窗口外复核点。原冻结方法、授权、策略归属与风控不变。到期不补。
在原资金核对返回申购未验证或原锁仍挂起时，仅合格原策略账户、非多头信号、策略库存和历次成交数均零、同窗新鲜账户无 BTC 可用及锁定、无 USDT 冻结、无挂单和遗留释放、期初已建立且前窗申购受理未结，返回 M6_TARGET_ZERO_ALREADY_FLAT_EARN_UNRESOLVED。该状态只说明目标和仓位均为零。不产生资金资格、订单、理财操作或核账写入。不得用推算余额、预置证明或后来收益代替原申购结算，买卖和资金路径仍用原有资格。未满足条件继续拒绝。既往窗口保留原结果，下一自然窗独立验。

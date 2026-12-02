# D1 资产数据质量收尾

> 2026-10-22 状态更新：本模块随4.1 **RELEASED — 已完成生产交付**；完整验收边界及非阻断观察项见[4.1结项记录](releases/v4.1.md)。下文保留原开发/隔离测试/待发布时点，不再作为当前部署状态；不据此推定真实数据已完整或全部自然场景已验证。

开发基线为 fetch 后的 `origin/main`：`b4a5047fab1b4d53d46729f98c752b62bb1fd290`。本批 L2，仅代码、隔离测试和 PR；不部署、不触发生产 prepare/同步、不修改余额、订单或交易设置。需求权威为用户提供的 2026-10-20 v1.0 任务说明；本文记录实现与验收，流程仍以 [PROJECT_GOVERNANCE](PROJECT_GOVERNANCE.md) 为准。

## 1. 定向 Gap Matrix

| 需求 | 分类 | 代码 owner / 原缺口 | 最小实现 / 人工边界 |
|---|---|---|---|
| P0-A issuer | EXTEND | [issuers.exposure](../backend/services/instruments/issuers.py) 原先只有 LI_AUTO；美团/PDD 落入 unmapped | 同一映射补 MEITUAN/PDD_HOLDINGS；按标准证券身份、币种和原生来源标识匹配。返回已映射中国直持股金额/比例、分母及未映射金额，已知中国敞口明确是下界 |
| P0-A 分类 | FIX | [TigerAdapter](../backend/services/broker_sync/tiger/adapter.py) 把所有 STK 当普通股；冻结基准 QQQ 被标 COMMON_STOCK | 在[原 verified classifications](../backend/services/instruments/verified_classifications.py) 增加有官方证据的 Tiger/QQQ:US/USD 限定记录；冲突 ISIN 拒绝。其他无证据产品仍 UNKNOWN，不建第二套分类 |
| P0-B 来源时间 | FIX / EXTEND | [Tiger](../backend/services/broker_sync/tiger/sync_service.py) 未消费 PortfolioAccount.update_timestamp；[IBKR get_account_info](../backend/services/action/brokers/ibkr.py) 用本地读取完成时间填 cash_as_of | Tiger 仅以 SDK 服务器资产更新时间填现金时间；证券时间仍 UNKNOWN。IBKR 本地 account_queried_at 与未知 cash_as_of 分开，不更改执行资金读取/TTL |
| P0-B 估值质量 | EXTEND | [asset_view.capture](../pocs/chatgpt_skills/asset_view.py) 原证券估值仅按自然日/秒阈值判断 | [原 market_hours](../backend/services/execution_plan/market_hours.py) 增加只读估值判断，使用本地 exchange-calendars；原交易触发判断不变 |
| P0-C 手工财富 | EXTEND / MANUAL_CONFIRM | [WealthService](../backend/services/wealth_service.py) 原 freshness 以编辑时间计算；旧有效余额可能显得新鲜 | 以 value_as_of、确认及记录时间的保守时效判断；原列表增加 quality_issues/review_required/update_path，U1 给出金额、日期、原因。真实贷款本金/银行余额须用户复核，不自动改值 |
| P0-C 养老关联 | EXISTING / MANUAL_CONFIRM | 原 _manual_totals 已按 included/already_accounted 重分类/扣除，holding_link_verified=False | 保持原金额口径及主表/副表，不按名称自动匹配。未证实关联继续 PENSION_HOLDING_LINK_UNVERIFIED，给出人工清单 |
| P0-D 资格 | EXTEND | [public_view](../app/asset_views.py) 原先仅 can_propose_rebalance=not issues | 同一个冻结输入上的 A/B/C 分级及逐项 blockers；原 bool 对应 C。按相关证券/分析用途判断，PEER 开始/输出均重核 |
| P1 现金/FX/同步 | EXISTING / 回归 | 原 U0 Run/claim/fence/FX、U2 fill_sync 仍为权威 | 不增加同步、现金、收益或任务体系。保留原币、BASE 排除、Last-good；无日期、fallback 或无效 FX 不获精确资格 |
| B2/B3、全量穿透 | DEFER | 不是当前资产质量缺口 | 不实现历史收益、实际佣金归因、交易 UI 重构、新账户或基金穿透 |

证据分层：已读取 Mini「4.1 部署」会话的国金发布验收记录，记录报告 Backend/Web/MCP 为上述 SHA、国金 Run 177 成功；附件记录后续三券商 Runs 178/179/180。本轮没有重新探测生产进程/券商；这些属于已有发布/业务证据，不能替代 D1 的未来生产验收。通过现有只读 MCP 取得 `asset-view:v1:56`，其原始数据与金样校验结果保存在仓库外私有目录；未调用 prepare，也未改写旧视图。

## 2. 唯一权威与合同

- 同步仍为原 SyncExecutor → SnapshotRun/Repository → Upsert；不修改 claim/fence、账户隔离和原币事实发布。
- 发行主体只合并 CNY 市值风险。理想美股/港股、国金 HGT/SGT 成员的账户、证券、通道、数量、成本和币种独立保留；不做 ADS 换股。ETF/基金不列为单一企业，也不按上市地猜 economic_region。
- 新 issuer 证据：[美团年报](https://www.hkexnews.hk/listedco/listconews/sehk/2024/0429/2024042900115.pdf)、[PDD 上市身份](https://investor.pddholdings.com/information-investors)、[PDD 业务及风险披露](https://www.sec.gov/Archives/edgar/data/1737806/000110465926050727/pdd-20251231x20f.htm)。economic_region 是本项目经济风险归属标签，不是注册地/交易所或收入地域穿透；PDD 的跨国业务不被描述为 100% 中国收入。
- [QQQ 官方产品资料](https://www.invesco.com/us/en/financial-products/etfs/invesco-qqq-trust-series-1.html)证明其 ETF/权益指数属性；未来正常同步通过原 canonical classifier 更新当前投影，不回写历史 Snapshot 或旧固定 payload。
- source `fetched_at`、`queried_at`、account_synced_at、positions_as_of、price_as_of、cash_as_of、FX rate_date 各自保留。Tiger 3.5.8 原 PrimeAssetsResponse/PortfolioAccount 将 updateTimestamp（毫秒）解为 update_timestamp；该字段只用于现金资产更新时间，不能证明证券报价时间。[SDK 对象合同](https://docs-en.itigerup.com/docs/appendix-object-detail)。无值/异常/未来值保留 UNKNOWN。
- IBKR accountDownloadEnd 证明本次读取完整，不证明 CashBalance 原始有效时间。只读账户摘要新增 account_queried_at，cash_as_of 无权威证据时为空；复用 pre-D1 成功 Run 时，原公开质量投影也去除旧本地下载时钟的来源资格，不改 Run 或旧固定 payload；原交易专用 get_cash_snapshot 及资金/报价 TTL 未放宽。U2 若因此缺现金时间仍返回未验证，不能伪造覆盖。
- 国金 GUI 查询时间继续仅作 queried_at；TXT 保存时间不变成估值时间，原生文件无法提供的持仓/现金/行情时间明确 UNSUPPORTED。
- 每个新固定 payload 在原 data_quality 中增加 policy_version=d1.1、security_inputs（来源/时间/FX/估值质量）、manual_review_required、analysis_eligibility、qualification_scope。Web/MCP/PEER 都复用原 public_view，不重新计算金额或持仓。

## 3. 估值与分析资格

`valuation_quality` 使用版本固定的本地 exchange-calendars（XNYS/XHKG/XSHG/XLON），处理 DST、假日、半日市；无网络调用，不改变原交易时段函数。日历范围外、未知市场、无时区或无来源时间均 UNKNOWN；不以工作日猜休市。[库的 session 合同](https://github.com/gerrymanoim/exchange_calendars/blob/master/exchange_calendars/exchange_calendar.py)。

- intraday：来源时间位于当前交易时段且距判断不超过 300 秒。
- recent_close：休市时，来源时间位于最近已完成交易日收盘前后 300 秒；仅日期精度必须另有 price_time_basis=close，日期等于最近已完成 session。周末/假日不按自然日误报 stale。
- stale：时间可信但不满足上述时效，或未来时间；unknown：来源/市场/时间语义无法证明。抓取新鲜不改变价格状态。

资格是用途相关的**分析数据条件**，不是交易安全校验。保留所有原 issues，不以删除告警获资格：

| 等级 | 条件 / 阻断 | 允许范围 |
|---|---|---|
| A 战略配置 | 有相关资产金额；金额无效或已知发布事实冲突时阻断。未知、旧行情、未映射公司、手工项目均披露 | 可解释比例、集中度与风险方向；未知敞口不假设为零 |
| B 金额规划 | A 的事实条件；重要资产分类/FX/行情估值须合格、发布可核对，成交待同步不得隐藏；整体公司敞口规划缺重要 issuer 时阻断；到期上下文不可用 | 允许大致金额，不承诺精确数量/限价。最近收盘可用于此级；持仓来源时间不足仍需明确说明 |
| C 精确参数 | 相关证券价格/数量有效、intraday，券商 CNY 市值反推的单位价不充当 HKD 限价；来源持仓/本账户现金时间、最近成功同步和冻结视图均在 300 秒内；FX 有效且 current；无待同步/发布冲突。30 分钟副本有效期不等于行情新鲜度 | 允许形成具体参数建议，仍必须通过 B0 原 live quote/WhatIf/资金/风险/Web 人工确认 |

重要性规则明确为选定投资资产**绝对市值总和的 1%**；仅用于 B 级重要未知项判断，所有金额仍保留和披露，不能豁免目标证券的 C 级条件。这是版本化、明示的分析政策，不是 force 开关。单标相关证券仍需其自身账户现金；其他账户的旧现金不越权授予或阻断该单标资格。

PR #27 定向修复政策（原 qualify_view 负责，不增加服务/Schema）：

- **B 级重要现金上限为 24 小时**，不同于 C 的 300 秒。最近成功券商读取必须在 24 小时内；存在明确 cash_as_of 时，该来源时间也必须在 24 小时内，不能用新 Run 或 captured_at 洗新。来源天然不提供时间时，保留 UNKNOWN/partial，可用有界的最近成功读取支持大致金额；小额或范围外现金不因此一律否决 B。重要现金已超期且刷新失败分别返回 CASH_SOURCE_TIME_UNVERIFIED_OR_STALE_FOR_PLANNING、CASH_SUCCESSFUL_SYNC_UNVERIFIED_OR_STALE_FOR_PLANNING、CASH_REFRESH_NOT_SUCCESSFUL_FOR_PLANNING。无效金额仍沿原金额校验拒绝。A 保留降级分析、原金额及 Last-good；重复 prepare 不更改来源时间。
- **C 级现金匹配同账户及证券结算币种**，优先已有 security_currency，否则 original_currency/currency。未区分 BUY/SELL 的通用分析须有同币种现金事实，缺少时返回 SETTLEMENT_CURRENCY_CASH_UNAVAILABLE 和 required_currency；不假设自动换汇、融资或购买力。已有可信 USD 现金时，同账户无关 HKD 的旧时间仍披露，但不单独否决 USD 单标 C。完整组合仍检查其全部相关现金。已知零/负余额可以分析，不代表足够下单，B0 原资金检查决定真实可支付性。
- **A/B/C 是不同用途资格，不要求机械嵌套**。单标 C 不代表全组合 B 金额规划获批；例如公司归属未知可阻断公司敞口规划，但不必阻断证据完整的单标参数。ChatGPT/Web 应显示 qualification_scope、各级资格及实际 blockers，不能把一个范围的资格扩大到另一范围。所有等级都不替代 B0 实时行情、WhatIf、资金、风控与 Web 最终人工授权。
- QQQ listing 修正仅用于已有证据覆盖的 Tiger STK/ETF 原生 wrapper，不能覆盖 OPT/FUT/其他不兼容类型；稳定 ID 冲突仍 fail closed，未知基金不猜测。

原 AnalysisRequest 新增可选 `analysis_scope=investments|net_worth`（默认 investments），原 symbol 仅在单标专业分析中限定相关证券（组合/收益分析不能借此缩小全组合检查）；不存在 force=true。贷款陈旧仅在 net_worth/偿债用途阻断 B/C，不阻断无关单标。未证实的 linked pension 影响全组合投资分母，保持保守阻断及人工待办；不通过重复计入解决。

PEER 获得同一视图及其等级/具体 blockers，返回时重新评估同一冻结来源。上下文到期依原 U1 拒绝专业结果；不切换 snapshot_id、不偷偷刷新。Web 使用最终质量，显示三级资格、来源时间和原财富更新链接。MCP 工具权限不变，只有既有 prepare 能触发受控同步。

## 4. 测试与证据

- [D1 合成回归](../tests/test_d1_asset_quality.py)：发行主体跨账户/通道、未知身份、证券分类、来源时间、现金/FX、假日/半日市/开市、A/B/C 及范围、人工贷款、养老金待核、同视图一致性和失败 Last-good。
- [D1 评审安全回归](../tests/test_d1_review_regressions.py)：将六个评审探针转为安全断言，覆盖现金 Last-good/失败/重复 prepare、24 小时 B 边界、小额与 UNKNOWN、结算币种和账户隔离、QQQ wrapper/ID 冲突，以及独立等级语义。
- [原 U1 故障/输出重核](../tests/test_u1_review_regressions.py)、[U1](../tests/test_u1_asset_views.py)、[U0](../tests/test_u0_review_regressions.py)、[U2](../tests/test_u2_review_regressions.py)及原 B0/同步/共享库/协议回归保持。
- [浏览器固定视图](../frontend/tests/e2e/asset-view.spec.ts)覆盖资格、人工待办、相同金额/ID及最终返回质量；原国金/财富/交易确认场景同时回归。
- v1:56 私有金样仅核对三家企业/投资分母/四个理想成员，未把真实账户或完整财务 payload 提交 Git；公开测试使用不同的合成数量/金额。旧生产视图保持不可变、到期状态不被伪装为当前。
- 全量 pytest、MCP 协议/同步专项、浏览器、Offline M5、lint/build、文档与四项 CI 的实际结果在交付报告及 PR 记录；未完成的不能标 PASS。

## 5. Schema、生产与回滚

**0 列、0 索引、0 新表，无 Schema/Digest 迁移。** 新字段位于原 Run context_json、WealthSnapshot payload_json 和只读响应。旧 u1.1 payload 没有 d1.1 policy_version 时保留原保守资格，不重新映射/改写旧快照；新分析任务重新捕获。原财富趋势与分析快照筛选语义不变。

新增运行依赖 exchange-calendars==4.13.2，沿原 requirements 安装，不建设日历服务。缺库/超出范围安全返回 unknown。未来发布须 Backend/Web/MCP/分析 worker 协调固定 SHA，确认受控 prepare 原鉴权及 SDK 版本；旧组件不理解 analysis_scope，不允许把混合版本当验收通过。

真实验收须另行授权：核对组件 SHA/严格 Digest；三家只读来源及 Tiger 真实 update_timestamp；必要同步写入须按原流程获得授权。新 U1 view 下比对 Web/MCP/PEER 金额、三公司成员、QQQ 分类及所有真实时间；无时间的来源允许 partial，不编造行情。贷款/银行现金/养老金关联由用户核实，验证主/副表、投资分母与外币日期；不自动订正生产数据。

回滚为原固定兼容组件 SHA；无需反向 DDL，不回填旧日期，不以旧数据库覆盖新业务事实。已产生的新固定 view 保留，只读展示新字段可降级；旧固定 view 不改。保留 U0/U2 后台任务和交易开关，本批不开展 B2/B3 或其他接入。

## 6. D1 生产验收遗留修复

用户报告 D1 已在 `933d15f07f84be554daedbd909b235e1f5d797dd` 完成生产验收，仅余以下两项；本次 Dev 修复从该最新 main 创建独立分支，不部署、不修改生产数据：

- **QQQ 发布证据**：Tiger Adapter 的原 classification_evidence 已保存 listing_symbol，但 PositionUpsert 重建证据时未传入。原 stock_type=COMMON 因此覆盖 verified ETF，后续发行主体投影误把 QQQ 当直持未知公司。原 `_snapshot_classification` 现在只传递已存 classification_evidence 中的 listing_symbol，不从 raw ticker/name 猜测；继续调用同一 canonical classifier/verified listing，保留 OPT/FUT 及 conId/ISIN 冲突保护。数量、成本、市值、Owner 和旧固定视图不改；生产后续正常同步的当前投影可修正，不能把代码交付当作已完成数据订正。
- **question Schema 兼容**：当前会话连接器元数据缺 analysis_scope；非敏感、带无效 snapshot_id 的参数探针显示，多字符问题在本地模型有效，却被连接器按 `\S` 拒绝，单字符 A 则通过该项检查。两次均在连接器参数层拒绝，未调用 PEER/券商。现有“刷新工具”入口已尝试，当前会话元数据仍旧，不把点击当刷新已生效。仅移除 question 在公开 JSON Schema 中的 pattern，改由原 AnalysisRequest 的 field_validator 拒绝空白；保留 min/max=1/6000、原问题文本、extra=forbid、analysis_scope 枚举、snapshot/账户/权限等约束。没有新工具或平行插件。
- **元数据发布验收**：后续另行授权部署新固定 SHA 后，在现有连接器刷新工具目录，确认分析工具 request 含 analysis_scope、question 无不兼容 pattern，再开新会话验证中文/多字符问题和净资产范围；空白、超长、错误枚举/额外字段必须仍在进入业务服务前拒绝。若仍不一致，核对 live tools/list 与实际进程/导入路径，不以部署 SHA 或本地 Schema 代替生产原始目录证据。本轮未直采生产原始 tools/list；不能用当前缓存继续失败来声称新代码已生产验证。[官方元数据刷新流程](https://developers.openai.com/plugins/deploy/connect-chatgpt)。

[发布链路及输入合同回归](../tests/test_d1_publication_regressions.py)覆盖真实 SDK 对象→原 Repository Snapshot→Upsert→固定视图、重复同步/旧视图不变及证券类型/身份冲突；[原 MCP 协议测试](../pocs/chatgpt_skills/test_protocol.py)验证实际 tools/list 与调用的 Schema、非空白服务端校验和原只读边界。零 Schema/Digest/服务/权限变化；真实生产重同步和 ChatGPT 新会话仍待发布授权后的验收。


## 日常使用与每日汇率（发布候选）

D1 前文为原交付记录。普通规划现使用最近成功券商数据，不再以原生持仓/现金时间缺失、手工确认年龄、单独的完整性证明缺失或已知旧汇率作为硬阻断。依然披露丢失或陈旧的时点。实际未来时间、明确的账户冲突、未归集成交、已知资金或市值缺口保持原保护。正式 A-min 范围证据和特定用途现金要求独立核验。原下单和成交合同保持隔离。

同源汇率使用现役 Backend APScheduler，北京时间每天 08:00 发布到既有安装根下私有 `run/fx-daily.json`。一次日任务事务锁外请求现有 Frankfurter 参考汇率，只发布账户库存涉及的币种和 USD。使用同一缓存生成每次当前读结果，原币数值与已存换算口径可核对时才投影。缺汇率或数据不能安全核对的金额继续使用已存标记。CNH 仍由现有同日 USD 交叉合同处理；两币种 CNY 交叉如日期不同会披露并标记降级。当天失败保留每币种上一次成功值。周末和假日继承数据源最近已公布参考值。参考价有独立抓取时点；[ECB](https://www.ecb.europa.eu/stats/policy_and_exchange_rates/euro_reference_exchange_rates/html/index.en.html)、[BI](https://www.bi.go.id/en/fungsi-utama/moneter/informasi-kurs/default.aspx)的同自然日发布晚于北京时间 08:00，08:00 读取的是当时最新已发布 fixing。

当前金额换算、估算和订单风险共用日报。成功的当前或上一次汇率一整天可用，更新失败保留原币种、来源日期及失败状态，订单风险读取日报并带回汇率依据。订单审核期间仅做本地读取。非法、缺失、币种不一致或未来数据继续拒绝；原币现金、实时交易报价、实际费用、资金与授权依原订单规则核验。历史模拟消费固定输入，实际成交仍以券商回执为准。

发布前由生产 Owner 核对既有 `run` 私有目录、共享路径与生产实际币种。若尚无有效日报，须安排获授权的首次受控发布并读回所需逐币种收据，再切换消费方；缺日报时外币写入及新同步汇率缺失会安全降级/拒绝，不能把历史猜值签成新日报。首份初始化用已安装候选中的同一 `FXService.refresh_daily`，从只读库存的 Position 币种、原币种和 WealthItem 币种，并结合已启用账户和交易结算币种，列出必需币种。CNY 为 1，Binance 的 USDT 按现有明示口径复用 USD。先在同一私有 `run` 目录的临时路径生成日报，使用候选的读路径逐项回读，确认必需币种都有正确货币对、有效正数及真实来源日期。任一币种缺失则保持原发布。全部通过后原子移到最终路径，再切换组件。优先与北京时间 08:00 对齐，若经授权在其他时段首次初始化，保留真实时间，沿日报日标记去重至下一次定时。已有有效日报沿原路径复用，回滚保留原快照与原文件。候选无需 DDL，独立回退应用组件即可恢复原读法。

行情只在原受控新 U1 捕获完成后尝试一个批次（最多 20 个证券），当前只读接口不主动调用报价。独立参考价时点跟券商原始估值时点分开；休市使用最近有效收盘，拒绝跨币种用错汇率。若行情失败，原冻结事实仍可用。已有固定快照、已成交汇率和历史收益原样保留。含未解决养老金金额关联的财富汇总继续以成对存储金额计算，并标记对应估值口径；持仓明细可同时披露独立的每日汇率投影。


### 独立行情与参考估值覆盖

国金原生港股通证券的挂牌币种与券商人民币估值独立核验。已验证的沪港通、深港通行使用冻结数量 × 独立港币行情 × 本次冻结的 HKD/CNY 日报，并在参考估值中保留原市值、原价格及换算证据。持仓身份、通道、原币与原始价格仍留在原行。缺少合格行情或汇率时继续使用券商估值。

IB01:LSE、CBU3:LSE 仅采用经核实的美元挂牌份额所对应的 AV 原始日线收盘。日线按伦敦最近已完成的交易日及日期精度发布，连续交易结束后保留 15 分钟以覆盖收盘竞价和价格发布。美股已发起的 AV 备用优先使用现有请求窗口。每日合格收盘跨当前工具和 U1 工作进程复用，原私有运行目录最多增加两个可丢弃的报价缓存文件。此前成功但已早于最近已完成交易日的收盘仅供独立查询披露为陈旧行情，资产参考估值继续使用券商原值。

原 `market_valuation_coverage` 附加适用、请求、合格行情、成功估值证券数及行数。金额使用同次冻结的原始人民币证券绝对市值，按行累计，适用证券数按证券身份去重。未支持市场仍计入适用范围；任何适用行原金额缺失时金额比例保留未知。现金、手工资产、低频基金及走原生现货估值的 BTC 单独处理。覆盖率只描述独立参考行情，正式分母和交易资格另行判断。

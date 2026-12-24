# B2 历史成交与收益归因

> 2026-10-22 状态更新：本模块随4.1 **RELEASED — 已完成生产交付**；完整验收边界及非阻断观察项见[4.1结项记录](releases/v4.1.md)。下文保留原开发/隔离测试/待发布时点，不再作为当前部署状态；不据此推定真实数据已完整或全部自然场景已验证。

## 1. 基线与定向 Gap Matrix

基线：fetch 后 `origin/main` = `462fc61668709971e27794bdeac486788423aae4`。用户确认 D1 已部署，本轮不访问生产。B2 是本 PR 候选，代码/Mock/CI 不证明真实历史已补全；不开发 B3 或全组合 TWR/MWR。

| 能力 | 分类 | 原 Owner / 代码证据 | 最小实现与 Schema |
| --- | --- | --- | --- |
| 订单与 execution 关联 | EXISTING / EXTEND | [OrderRecord](../backend/services/action/models.py) 的 owner/key/raw/fill_sync_json；[IBKR list_execution_details](../backend/services/action/brokers/ibkr.py) 已按 acctCode 查询并再次过滤账户，含 execId/permId/orderRef/shares/price/time/commission | 复用原 Adapter，补 detached sec_type/multiplier；订单累计量不是逐笔历史，不改原订单表 |
| IBKR 超窗口历史 | IMPORT | 原 Adapter 只提供 Gateway 有限近期窗口；全仓无 Flex 历史持久化 | 严格 Flex XML / 单 Trades 节 CSV EXECUTION 导入；两张最小事实表 |
| Tiger 历史 | DEFER | tigeropen 3.5.8 本地 TradeClient.get_transactions 为 prime 账户接口、带分页；get_filled_orders 是订单级；现有 [Tiger Broker](../backend/services/action/brokers/tiger.py) 未提供原生逐笔历史合同 | 不把订单均价拆成 execution；实际账户权限、交易/费用字段及历史报表样例待验；本批不另建适配器 |
| 国金历史 | DEFER | [三文件解析](../backend/services/broker_sync/guojin/native_exports.py) 是当前持仓/资金而非历史成交 | 不把持仓或截图反推买入；后续需真实逐笔历史导出和身份合同 |
| 当前成本/参考盈亏 | EXISTING | [Tiger](../backend/services/broker_sync/tiger/adapter.py) 读 SDK average_cost/unrealized/realized；[IBKRPortfolioAdapter](../backend/services/broker_sync/snowball/adapter.py) 读当前 average_cost；[PositionSnapshot](../backend/services/broker_sync/models.py) 有成本法标签 | 仅对账，不覆盖 Position 成本或券商参考数值；adapter 成本法标签不等于本轮已核实真实券商会计方法 |
| 当前收益分析 | EXISTING / EXTEND | 原 [Portfolio](../backend/services/portfolio_service.py)、[analysis captured_evidence](../pocs/chatgpt_skills/analysis.py) / decision_engine 仅当前持仓账面表现 | 保留；新增独立 historical_attribution 证据，不修改 decision_engine |
| 移动加权、历史归因 | EXTEND | 没有可信完整历史计算 Owner | 在原 Portfolio 业务域 [portfolio_history](../backend/services/portfolio_history) 增加唯一历史算法；不影响财富统计 |
| 历史 FX | EXISTING / EXTEND | [FXService.get_quote](../app/fx_service.py) 已支持指定日期及 historical 质量 | 仅显式导入阶段补源，实际 rate_date 必须等于资金流日期；缺失保持未知，无新 FX 服务 |
| 覆盖/期初/分红 | IMPORT | Run 是持仓发布证据，不能证明历史无遗漏；原固定视图可冻结同一数据库 | 导入证据表记录来源/时间窗/人工核对证据；真实分红逐笔，缺源阻断相应结论 |
| 历史 6 笔 Owner 缺失 | FIX（查询边界） | 新 [owner_scope](../backend/services/portfolio_history/imports.py) 复用已有 Position/Run/显式订单归属；NULL 不作证据 | 本轮仅合成六笔 NULL owner 测试；生产实际数量/映射未调查。不认领 Portfolio 1、不改原订单。账户有独立归属证据时可读报表事实，原订单关联保持 NULL |

没有发现需另建订单/持仓/现金或任务平台的架构阻断。风险按 L3 Schema/历史金额质量处理，真实导入、迁移、部署另行授权。

## 2. 事实、导入与权限合同

权威：[sources](../backend/services/portfolio_history/sources.py) → [imports](../backend/services/portfolio_history/imports.py) → 两张事实表 → [query](../backend/services/portfolio_history/query.py) / [calculation](../backend/services/portfolio_history/calculation.py)。不从 OrderRecord 的平均价/当前持仓反推 execution；不调用 place/cancel/replace。

- 执行主键是 broker + account + kind + external_id（执行使用真实 ibExecID/execId）；同单多次部分成交分别保留。相同事实幂等；已知数量/价格/时间/身份或费用冲突整批回滚。缺失佣金、税费、原订单引用或历史 FX 可由后续报表补充，保留导入证据。IBKR correction suffix/原交易修正拒绝自动处理，避免将修正当新增成交。
- XML 按 FlexStatement 的真实 accountId 过滤；选中账户内的混合/缺失账户证据拒绝。CSV 支持一段 Trades 表，要求稳定 execution ID、明确 EXECUTION 级别；不是通用报表猜测器。XML 外部实体/DTD、过大/畸形数据、订单/closed lot 行拒绝。当前支持 UTF-8；真实其他布局先补隔离样例，不宽松猜测。
- UTC 规范化保留执行实际时间；无时区的 Flex 时间必须显式提供已确认的 source_timezone，DST 重叠/不存在时间拒绝。分红可保留日期精度，不伪造瞬时时间。coverage_end 为排他边界，原报表日期边界按来源时区转换校验。
- coverage 的 complete、opening_zero、corporate_actions_reviewed 仅是请求；资格由第 7 节 v2 的绑定报表、导出范围与独立期初原文附件核验决定，evidence_ref 仅作备注，不因记录缺失、查询成功或空账户而自动授予。按账户或 instrument_keys 限定；区间缺口、字段/现金流不支持、后续新增回溯事实推翻旧覆盖声明时降级。每个导入保存事件身份集合，不能用旧完整报表为后来缺失事实背书。
- 历史近期采集调用原 IBKR Adapter，先校验配置账户及已有归属，始终 partial；不宣称 Gateway 已覆盖开户至今。实际可回溯窗口受 Gateway/TWS/版本配置影响，代码不假定固定天数。
- 显式 owner 为既有 Position / SnapshotRun / OrderRecord 中非 NULL 的同一物理账户与唯一 Portfolio；ibkr 交易和 snowball 持仓别名沿用。不同 Portfolio 证据冲突拒绝。历史已清仓账户可由原 Run/显式订单证明；无证据则待人工核对，不新建账户库。
- 私有报表/coverage 文件只在仓库外、0600 读取。DB 事务开始前完成解析/FX/券商读取；短 BEGIN IMMEDIATE 内再次核对 owner、执行去重和事实冲突，一次提交。异常只输出安全原因码，不回显账户、原始异常、凭证或文件内容。

[IBKR 官方执行/佣金说明](https://interactivebrokers.github.io/tws-api/executions_commissions.html)区分逐笔成交与佣金回报及受配置影响的近期窗口。[Flex Trades 字段说明](https://www.ibkrguides.com/reportingreference/reportguide/tradesfq.htm)区分 execution、order、closed lots，提供 execution ID、实际佣金及币种；原报表盈亏口径与系统法分开。[Tiger 原生历史入口](https://quant.itigerup.com/openapi/en/cpp/operation/trade/tradeList.html)不能替代实际账户/报表验收。

## 3. 成本与收益语义

所有数量/原币金额为 Decimal，JSON 使用十进制字符串；不经过二进制 Float 计算交易成本。当前 Position 原有 Float 投影只作单独对账。Flex 佣金/税是带符号现金影响，规范化成本取反号；Gateway commission 是原正成本，返佣不取绝对值。

- 默认系统法为 long-only 移动加权：买入增加价款与真实费用成本，卖出按当时平均成本结转，卖出实际费用扣减一次。买入费用分配到已售/剩余成本。零/负费用按真实返佣保留；缺佣金/税费或异币费用时净成本/净收益保持 NULL，不把估算 WhatIf 代入。仍可输出已证实的原币毛价格收益和逐笔事实。
- 真实 broker_cost_basis、fifoPnlRealized 及当前 broker average_cost/reference P&L 独立呈现为券商口径；系统移动加权与其差异明确返回，不强行调平。衍生品、非 1 multiplier、卖超已知多头、缺顺序证据、缺期初/连续覆盖不计算可信已实现收益。
- 未实现收益还要求同证券/账户/币种、数量对账、U0 发布指纹、D1 行情来源质量及可排序的持仓/价格时间，历史覆盖到估值时点；不能用 fetched_at 冒充。清仓历史可在已证实成交窗口内以终值 0 计算，不宣称未来仍零持仓。
- 只有真实现金流才计分红、预扣税或利息；累积型 ETF 净值增长属于价格，不另计息。无法证明独立于成交费用的其他费用/现金流保留证据并阻断总收益，不重复扣减。净归因分价格、分红、收入税、利息、其他现金流、真实交易费用及残差。
- 多次资金流入/流出只可提供明确命名的 profit_on_cumulative_outlay，绝不称为 MWR/TWR。holding_period_return 仅允许一个初始资金日期、无中途提款/分配、完整现金流及有效终值；annualized_return 另要求至少 365 天及可定义正终值。其余返回具体原因，不建全组合 MWR/TWR 引擎。
- FX 导入只复用原 FXService 指定日期，实际来源日期和 historical 质量均匹配才存入；查询不联网、不自动用今日 FX 补历史。CNY 总收益要求每笔原币现金流及终值有日期证据；现金流必须匹配来源业务日/结算日，不默认使用 UTC executed_at 日期（第 7 节）。单次初始资金使用首笔汇率桥接，FX 分量包含交叉项；多日期流入流出 FX 归因暂不分解，明确返回缺口/残差。

## 4. 查询、MCP、PEER 与固定视图

新增原只读工具 `get_trade_history(request)`：account_ref（不可逆历史账户引用）、symbol 或 conid、start/end、limit 1–200、offset、可选 snapshot_id。按配置的 Portfolio 过滤；客户端不接受 raw account_id/portfolio_id/refresh/import/force。每次查询同一只读 SQLite 事务，最多 10000 个事实、200 个证券组；超限明确拒绝。分页只裁显示事实，成本仍从已知期初计算，不能从用户筛选起日重置成本。

返回逐笔执行/现金流、实际佣金、broker/local order 关联、来源/导入/执行时间、分账户/证券/币种的收益和覆盖区间。原始账户、orderRef、evidence_ref、原异常不返回。历史 account_ref 按 Portfolio/broker/物理账户派生，持仓清仓后仍稳定，与原投资展示的平台分组引用区分；它不授予权限，授权仍核对原 Owner 及已证实导入绑定。费用补源保留逐字段证据 import_id 与来源 SHA。本地订单关联还要求同 Owner、同证券及方向，歧义保持 NULL。原八项只读工具保持，新增后默认九项只读；独立 prepare 启用时共十项，权限不变。Web 复用 `GET /api/portfolio/trade-history` 同一查询，不开发新历史交易页面或写 API。

有 snapshot_id 时沿原 `load_view/frozen_input` 读冻结数据库，不修改 payload 或新建快照体系；旧视图缺历史表时返回 HISTORY_SCHEMA_NOT_AVAILABLE。新导入不改已冻结历史证据。原 PEER 旁路证据 `evidence.historical_attribution` 来源同一数据库，问题上下文仅传前 20 组、说明范围截断；原 current-holdings performance 计算/decision_engine 不改，也不将历史估算冒充券商确认。

## 5. Schema、生产迁移与回滚

必要性：订单表不能表达同单多个 execution；Run 不能证明历史覆盖。仅增加：

| 表 | 字段职责 | 索引 |
| --- | --- | --- |
| portfolio_history_imports | id/Portfolio/broker/account；source/digest/imported_at；coverage_start/end；evidence_json 保存文件 SHA、覆盖/期初/过滤范围、事件身份与来源问题 | uq_history_import(broker,account_id,source,digest) UNIQUE |
| portfolio_history_events | id/Portfolio/broker/account；kind/external_id；instrument_key/symbol/currency/executed_at；import_id 外键；payload_json 保存 Decimal 事实、真实费用、历史 FX/报告参考及补源证据 | uq_history_event(broker,account_id,kind,external_id) UNIQUE |

共 2 表、2 个显式唯一索引，0 个既有字段/索引修改；主键隐含 SQLite 索引另计。不是订单状态机、余额账本或持仓库。无新依赖。

复用 [原迁移脚本](../scripts/migrate_b0_safety.py) 的显式 `--stage b2` 与 [严格形状](../app/b2_schema.py)，不新建迁移框架。共享模式启动只校验不 DDL；旧严格 receipt 需经显式迁移更新 digest，不手工改值。

后续另行授权的发布顺序：

1. 核对固定 main ancestor SHA 与 exact-commit 四项 CI、当前 Owner/组件/契约，记录旧入口。
2. 停写并协调 MCP/Backend/读取；使用原 `plan --stage b2 --database … --contract … --plan …`，克隆演练仅建空事实表、验证目标 Digest/唯一索引和原数据 inventory。
3. 原 `apply --stage b2` 指定全新私有 backup/receipt 并 `--writers-stopped`；备份与 inode 保留、短事务目标核验。中断保留停写，按原 resume-contract 核对精确目标，不能猜修 Digest。
4. 统一 Backend/MCP/分析 worker 固定 SHA，复用原环境与权限；重新启用写入前原 mark-writers-enabled 收据必须落盘。无 Web 源码变化，无交易权限变化。
5. 先验健康/契约和原功能，再另行授权私有历史导入。输入可以默认 dry-run（独立证据附件及范围见第 7 节）：`python scripts/import_trade_history.py --database … --contract … --portfolio-id … --account-id … --flex-file … --coverage …`。真实账户/文件名不得贴公开日志；无 `--apply` 不写库，`--recent-ibkr`/`--historical-fx` 额外读取也须单独授权。覆盖 JSON 须含明确来源时区、UTC 起止、account/instruments 范围及已核实 evidence_ref；不能把 opening_zero/complete 当免核验开关。
6. 抽样核对 IB01/CBU3 原始 execution、分批、佣金币种、报表成本法、分红/税及日期，先补齐开户/期初到估值的区间。已缺 owner 的 6 笔保留原订单，只有独立账户/Portfolio 证据充分才建立查询关联。Tiger/国金原生历史样例未验不标启用。
7. 实际 Web/MCP/PEER 同一 snapshot 对账，区别当前浮盈、历史已实现、持有期及未知；ChatGPT 既有连接器刷新目录后新会话验收新只读工具。

回滚：未恢复写入且 inventory 未变时才可原 restore-prewrite；产生任何新事实后禁止旧备份覆盖。优先回滚兼容组件、保留新增表及更新后严格契约，协调旧读取端确认可忽略新表；不要自动 drop 历史事实或反向删除。不得回退到 PR #29 修复前的 B2 收益读代码提供历史结果；必要时使用兼容的 D1 组件关闭历史能力并保留新表/契约，或前滚修复。源码回滚不撤销券商订单。所有生产动作本轮 NOT_RUN。

## 6. 隔离证据入口及待验收项

- [历史金样/并发/冲突/覆盖/权限](../tests/test_b2_history.py)：分批买入/部分卖出/清仓、费用/FX 未知、修正、回溯事实推翻旧完整声明、跨市场和六笔 NULL owner。
- [原固定视图/API/PEER](../tests/test_b2_frozen_and_api.py)：费用后补不会修改旧视图；Web/MCP 读结果一致，原资产统计不变。
- [显式 Schema 演练](../tests/test_b2_schema.py)：精确 2 表 2 索引、原收据/旧数据、克隆目标、幂等、中断恢复和新事实后禁止备份覆盖。
- [原 MCP 协议](../pocs/chatgpt_skills/test_protocol.py)：实际工具目录、原权限、历史金样、脱敏和拒绝客户端导入/越权参数。

本轮仅合成事实和隔离库；真实执行日期、费用、Flex 布局/时区、历史完整性、真实 Owner、分红/FX 覆盖及 ARM/生产组件仍需发布后独立验收。历史数据不足是可解释 partial，不以清除 partial 为交付标准。

## 7. PR #29 定向修复后的覆盖、日期与截止合同

本节替代第 2–3 节中仅凭人工 complete/opening_zero/evidence_ref 即可授予资格的旧描述；逐笔原始事实、移动加权算法及原交易权限不变。修复仅扩展原 JSON 合同，**无额外 Schema / Digest / 依赖变更**；B2 原有两表/两索引的显式迁移仍适用。

### 覆盖证据 v2（R01）

`Coverage.report_evidence` 必须绑定 broker、account_id、当前来源文件 `document_sha256`、完整 UTC 区间、来源时区、filter_scope/instrument_keys 以及 sections。`definition_sha256` 与 `locator` 指向操作员核实的实际导出定义/过滤范围文件。解析器独立记录实际文件 SHA、账户、时区、区间和真实章节；声明必须匹配这些事实。XML 缺少 CashTransactions 不视为无现金流；缺少 CorporateActions 章节不授予公司行动覆盖。当前单 Trades CSV 仍可导入，但不能单独证明完整覆盖。

`opening_evidence` 逐证券提供独立来源文件 SHA、账户、broker、instrument_key、as_of、quantity 和原文 locator；零期初仅在 quantity=0、时点等于覆盖起点且身份全部匹配时取得。期初/导出定义文件必须通过 CLI 重复参数 `--evidence-document /private/path` 以 0600 权限读取，实际 bytes 哈希与证明一致且不同于当前交易文件；解析、文件读取、哈希和 FX 均在写事务前完成。原 evidence_json 只存哈希、定位、适用范围和已核实文件清单，不存附件原文。

人工核实仍负责对照真实原文，不能制作一个空文件或不相关附件冒充期初/导出定义。生产需保留原文件与对应定位，逐项核验开户/期初、报表章节及证券过滤；哈希证明绑定及防错，不代表系统能替代人工判断任意 PDF/截图的会计含义。`evidence_ref` 仅作私人备注，不是授权或完整性证据。没有附件或范围匹配失败时仍允许保存已知 execution，覆盖资格降级，完整净总收益/HPR/年化为 NULL；已证明的分项照常返回。旧 v1 收据即使标 complete 也不获得 v2 资格，不自动补造证明或回写旧固定视图。

默认 dry-run 现在同时返回 `coverage_quality` / 安全 `coverage_issues`，可在 `--apply` 前发现缺证据。示意（真实路径/账户不贴公开日志）：

```bash
python scripts/import_trade_history.py --database … --contract … --portfolio-id … --account-id … --flex-file … --coverage … --evidence-document … --evidence-document …
```

### 来源日期、日期精度及 FX（R02/R03）

事件 JSON 保留原始来源时间 `source_time_raw`、`source_timezone`、`source_local_date`、`source_date_semantics`，并保留原 UTC executed_at 与 time_precision。实际 `settleDateTarget` / `settleDate` 可形成 `fx_date` / `broker_settlement_date`；现金流来源时间可形成 `broker_cashflow_date`。只有 execution instant、没有已证明的资金流业务日/结算日时，FX 保持未知，**不从 UTC 日期自动推断**。历史 FXService 必须返回与 fx_date 完全一致的 historical 报价；查询再校验该业务日，而非用转换后的 UTC 日自证。同一 instant 的 XML/CSV 原始时间格式可不同：首次表示保留，后续表示按 import_id 记录在 source_time_evidence；来源日冲突时不授予 HPR/年化。补源仍不能改写已知资金流日期、数量、费用或错误旧 FX；已知事实冲突继续拒绝并交人工核对。

纯日期是来源时区的整日区间，DST 日可能为 23/25 小时，绝非真实午夜瞬时事件。查询 start 包含、end 排他；整日明确在范围外则排除，明确全日在内才纳入。日内交叉、跨时区或来源时区未知无法证明时，从确定集合排除，返回 `uncertain_events`（脱敏事件身份）及 `HISTORY_TIME_BOUNDARY_UNCERTAIN`；相关归因不提供完整总收益。start 仍只裁展示，成本沿用完整前置事实；end 同时限制展示及归因。分页不改变成本。

### 共同截止及最近收盘价（I01）

返回 price_as_of、positions_as_of、cashflow_coverage_end、calculation_cutoff、attribution_as_of 和 common_cutoff_coherent。可信持仓估值以实际持仓时间为共同截止，价格可为明确披露的最近交易日收盘价；原日期收盘证据仅通过现有交易日历解释为该场收盘时点，不伪造券商原始时间。价格晚于持仓、历史未覆盖持仓截止或现金流晚于截止/无法确定时，对应完整总收益/HPR/年化为 NULL。历史未覆盖持仓截止时也不输出可信当前未实现收益。

1 月 2 日收盘估值与 1 月 3 日纯日期分红不能组合成标记为 1 月 2 日的总收益。若有 1 月 3 日实际现金流 instant 且早于可信持仓截止，可按共同截止计算，同时以 `RECENT_CLOSE_PRICE_PRECEDES_COMMON_CUTOFF` 披露旧价。无法形成完整区间时仍展示已证明的 execution、分红、费用及相应分项；不偷偷刷新或改变 U1 snapshot_id。

正式安全回归：[PR29 review regressions](../tests/test_b2_review_regressions.py) 覆盖原 5 个缺陷场景、2 个独立控制、缺证/过滤/旧收据、午夜/日内/DST、1170.4 CNY 正确 FX 金样及共同截止；原成本、Owner、跨连接、MCP 和固定视图回归保留。真实 Flex/Owner/原始独立附件及生产数据订正仍需另行授权核验。

## IBKR P1 近期执行同步

同一已配置 IBKR 账户的定时与按需同步复用 ReadonlyIBKRClient、原 Adapter、SyncExecutor、Repository 和 Run。先验证库存与现金，再有界读取 Gateway 可见的逐笔执行。B2 继续用 `ibkr` 和完整 Execution ID 归集，库存的 `snowball` 标识沿用。执行场所与主上市市场分别保存。ConID、证券类型、币种及已证实上市关系用于证券关联。原生时钟存在时与规范化 UTC 交叉校验，缺少原生字段保留为空。佣金以相同执行与账户的官方回包为准，迟到费用可在后续查询或 Flex 同一执行中补齐。

成交捕获在数据库写锁外发生。`import_batch(commit=False)` 的外层调用者负责提交及回滚。IBKR 预期历史证据冲突仅回滚 B2 savepoint。账户身份、数据库、fence 与必要 FX 异常防止当次发布。Binance 继续使用原外层原子提交。成交订正族或已知经济字段冲突待人工核实。外部成交可独立读取，缺少对应本地订单时保持空关联。

Run 的 `history_query` 投影查询完成信号、Gateway 可见范围、查询时钟、`queried_count`、`deduplicated_count`、`inserted_count`、`existing_count`、`fee_enriched_count`、`failed_or_conflict_count`、`unprocessed_count` 与 `committed`。补费计数包含在已有计数内。批次证据拒绝时计一次失败，未处理数记录其他未提交输入。查询成功的零行和无完成信号的查询失败分别披露。正面回执以外层 Run 成功提交为准。近期查询仅覆盖 Gateway 实际可见的执行。完整收益资格继续依赖原 Flex 报表、连续覆盖、独立期初、费用和汇率证据。

现有 `get_trade_history` 读取 B2，`get_trade_and_sync_status` 的账户分支读取 Run 和经过 B2 导入收据验证的目标执行。`start_account_sync` 继续由已启用的私有连接直接触发指定账户同步。生产验收独立核对现役客户端可见性。若原执行超出 Gateway 窗口，可经单独授权用冻结证据或同账户 Flex XML 回补。回补与现役 API 覆盖分别记录，验收复用已存在成交。


### Activity Flex 自动补证

- 完整 Backend 的原 22:00 调度和 `start_account_sync` 共用 IBKR Run。完成 Gateway 库存及近期执行读取后，在数据库写事务外使用 Flex v3 生成报表并用原 ReferenceCode 轮询。进程级请求间隔、35 秒下载预算、受控轮询及 1018 退避复用同一下载流程。过期凭据、报告生成中、网络失败与缺少配置分别返回安全原因。官方接口见 [IBKR Flex Web Service](https://www.interactivebrokers.com/docs/web-api/flex-web-service/introduction/)。
- 从报表时区的上一个日历日起，向前取含结束日的 7 天。北京时间 22:00 对应纽约上午，当前纽约交易日仍由 Gateway 覆盖。以 Flex 实际返回区间为准，要求报表属于同一已配置账户且存在逐笔成交章节。报告尚未就绪时继续发布已验证的 Gateway 及库存事实。Flex 获取、B2 导入、排除、实际覆盖区间与续接缺口由 `flex_history_query` 独立回执。成功历史使用各自的 savepoint，数据库、owner 或 fence 异常遵守原外层回滚。最多保留最近 16 个不相交报告区间并披露截断；滚动窗口外缺口通过另行授权的私有历史补取处理，不自动宣称完整覆盖。
- 北京时间 22:00 定时持仓发布成功后，Activity、实际发起的 Trade Confirmation 和 Performance 分别检查下载结果。网络中断、超时、限流、报告仍在生成、临时服务错误或预算不足时，仅失败的报表按原账户、原截止日补查。原调度器每分钟检查本地回执，距原发布或上次失败结束满 10 分钟才发起下一轮，首次之外最多三轮，成功即停。凭据、配置、账户、格式或证据冲突不自动重试。每轮复用原报表生成和短轮询预算。原 Run 保留首次失败及补查次数，重启不清零、漏过的轮次不集中补打；新成功同步接管后或到 23:58 停止发起。补查复用原去重和发布，不重新抓持仓，不改变持仓时钟、历史冻结或零点任务。耗尽后保留缺口和上次有效覆盖。
- 在原 Backend 私有环境提供 `IBKR_FLEX_TOKEN`、`IBKR_FLEX_QUERY_ID` 和 `IBKR_FLEX_ARCHIVE_DIR`。归档目录由运行用户预先创建，权限为 0700，路径须为非符号链接的规范绝对路径。原始 UTF-8 XML 按 SHA256 以 0600 保存。报表时区默认为 `America/New_York`，如模板另有经过证据验证的时区，使用 `IBKR_FLEX_SOURCE_TIMEZONE`。Token 仅由执行同步的 Backend 进程消费，不传给 MCP Worker。部署预检确认原启动器传递对应键、正式账户匹配及归档权限；本次 PR 不更改现役配置。
- 首次初始化在获得独立授权后，用私有运行环境执行 `python scripts/import_trade_history.py --download-flex-recent`，下载并归档最近 30 个自然日的正式报告，不打开数据库。默认截止至报表时区前一日。已知当日正式报表已生成时，可用 `--flex-through YYYY-MM-DD` 指定截止日期。复用原 `--flex-file` 与 reviewed coverage 流程，先默认预检，再按单独批准决定是否 `--apply`。以真实 Run/导入回执核对 Execution ID、实际零佣金与缺佣金、有证日期和仍缺的期初。生产 Flex 通过不能代替 Gateway 原生非零成交验收。
- IBKR 来源的真实 `CASH` 币对逐笔归为 `FX_CONVERSION`，保留执行、费用及排除依据。Flex 以私有 XML 和 B2 证据元数据保留，Gateway 以原私有 Run 证据保留。历史遗留的 IBKR `CASH` 执行在证券读取与收益中排除并披露原因，持久记录保持原样。异常或未知类型报告拒绝原因。逐笔金额与佣金仍用原 Decimal，缺完整期初、转仓、公司行动及窗口证据时成本/收益资格保留 UNKNOWN。


### 期间收益证据

独立可选 Backend 私有键 `IBKR_PERFORMANCE_FLEX_QUERY_ID` 指向同一账户的按日报告 Activity Flex 模板。复用原 Token、原件目录和下载节奏。原 22:00 或指定账户同步先处理原 Activity、TCF 和持仓，收益证据仅占其余原总 Flex 预算的最多 16 秒。同一任务最多发起一次收益证据报表，失败由独立 Run 回执展现。未配置时不调用，凭据不传给只读 MCP Worker。

原报表保留日结 NAV、原币账面现金、已结算现金和币对。收益投影独立核对 Cash Transactions、Statement of Funds 的稳定身份及 Cash Report 的原币合计后才保存本金事件。原件日结时钟不能直接作为北京时间零点，缺乏确认的本金覆盖、转账、融资、结算和零活动不能自动升级为完整。已验证经济事件通过原 HistoryImport/HistoryEvent 期间命名空间保存；原 B2 成交、币对换汇及普通收益不重复归集。收益写入使用原同步事务内 savepoint，证据冲突不覆盖既有历史事实。

显式历史补证沿同一导入脚本的 `--performance-file` 分支。选择 IBKR 或国金、私有共享库合同与北京日期区间（右开）；国金还须提供现有私有 Native 账户配置。默认预检，真实导入须明确授权后才可用 `--apply`。国金资金明细中的股东标识逐行匹配原 allowlist；未核深圳或无股东身份的行保留缺证，不能输出已核事件。无柜台发生额的冻结/解冻不当作本金或费用。端点对账单与流水证据分开核实。

### Trade Confirmation Flex 条件式补证

- 可选私有配置 `IBKR_TRADE_CONFIRMATION_QUERY_ID` 指向不同于 Activity 的同账户 XML / Execution 模板。复用原 `IBKR_FLEX_TOKEN`、归档目录和报表时区。配置缺省保留原路径。没有新增调度、接口或权限。部署时只需由原 Backend 私有启动环境注入此键。
- 原 22:00 或指定账户 Run 完成两路读取后，从同账户最近成功完整的 IBKR 库存及当前库存比较持续存在、ConID、币种和上市身份稳定的股票或 ETF。只用两次观察之间同账户已有执行解释变化，按完整 Execution ID 去重。时间不明、超过 36 小时、观察边界重叠、身份变化、已知公司行动或订正等保留 UNKNOWN。数量差额可触发补证，不能生成成交或归因给某个交易。前次无可信库存或库存不变时保持原回读，旧差额不会反复触发。
- 仅当差额对应的报表时区日期足够明确、超出 Activity 已观测覆盖时才补查单日。同一 Run 最多一次 Trade Confirmation 下载，两个 Flex 请求共用 55 秒预算，沿用原有界轮询、节流及失败隔离。原计划任务和指定账户入口不变。正式 Activity 日期水位继续从实际成功的 Activity 回执合并，TCF 不推进该水位。若用于判断的临时成交批次后来未提交，当前回执显示未能核实差额。
- 原包络承载 `type=TCF` 和 `TradeConfirms/TradeConfirm`。明确校验来源类型、行与账户、报告/交易日期、独立完整 Execution ID、精度与订正。原件哈希绑定原始 XML。报表交易日期与原生执行日期分别保留。已证 CASH 币对按原路径保留实际费用、日期与排除依据。跨出报表日期边界的非现金执行仍 fail closed，等待实际证据支持适配。
- `trade_confirmation_query` 独立记录触发、查询、实际范围、持久化及安全失败原因。第三源复用原 B2 savepoint、补佣金及冲突保护。时间/权限/限流/报表滞后等补证失败不阻断正常 Gateway 和库存提交。不扩大完整历史成本和收益资格。生产前已有的静态差额需要另行授权后以原私有报表通过 B2 的 `--flex-file` 补证。

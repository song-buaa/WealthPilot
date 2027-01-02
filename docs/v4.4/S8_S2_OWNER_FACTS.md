# Astar 双顶做空策略 R03 · 4.1 / 4.5 联调合同

候选方法 `S2-Astar-B-v1`。方法指纹 `c462c5b3ca370efab0dbeaa9dd7e1893a33d48fe4f864dc9a05616d76c71da28`。接口版本 `wp.s2.owner-input.v1`。接口版本变化与策略方法分开。只用现有私有 Owner 入口，本文示例字段不授予账户权限，也不作为实时资金凭证。GitHub 仅留字段、摘要和脱敏判定。

## 4.1 同户原生快照 `native`

共同封套用于两方数据。字段 `schema`、`issuer`（`4.1` 或 `4.5`）、`owner`（私域中原 `[portfolio_id, account]`）、`method`、`policy_ref`、`authority_ref`、`complete`、`observed_at`（UTC 毫秒）。账户、方法与已签独立授权必须完全一致。两份资金观察从原生资金采集起共用一个 10 秒窗口。资金历史、余额、分配、钱包和 ENTRY 复核沿用原始截点。10,000 毫秒仍可核验，超出即拒绝，后续读取不能续期。授权和信号到期独立生效，持仓保护、撤单、退出及恢复仍按原 2 秒检查。

|字段|含义|
|---|---|
|`denomination`|`USDT`|
|`identity_verified`、`credential_source`、`credential_source_verified`、`connect_reachable`、`region_product_eligible`、`withdrawals_enabled`、`futures_allowed`、`transfer_allowed`|4.1 在同一新鲜快照证明已批准 CONNECT 可达、现有受控 BTC/M6 量化凭据来源 `BINANCE_QUANT` 与原生账户一致，并核实际权限及地区/产品资格。提款必须关闭。公共时钟仅证可达性，账户和权限须由同一凭据的原生签名回执证明|
|`hedge`、`multi_asset`|双向、单资产要求；配置实值|
|`orders_complete`、`position_complete`、`history_complete`、`inflight`|全量证据及在途检查，缺失或不确定时阻断新增|
|`wallet_settled`|精确十进制字符串，`spot`、`earn`、`um` 各为当期原生已清范围；不可用或未清不进字段|
|`occupied_s2`|仅本策略自有仓与挂单占用，每个币一个桶，金额为 USDT。部分成交与余单不可重复占槽|
|`symbols`、`configurations`、`venue_observed_at`|原生交易规则和逐标的设置，经原 `contract_grid` 适配，该部分最近 60 秒。只接受目标池、isolated 1x、合法交易格点及额度|

保护恢复仍使用 `restore(row)` 返回 `position`、`m6_gap`、`quantity_step`、`net_release`。Position 含 `owner`、`sample_id`、`asset`、`at`、`complete`、`exclusive`、`side`、`unknown`、`entry_state`、累计 `entered/reduced/position`、保护 `stop_qty/take_qty/protect_state`、`first_fill`、`trigger`、`owned_entry_id`、`owned_protection_ids`、`revision`、`settled`、`owned_free_um`。现役恢复使用原审计键，子单填充归属须由父单交易所回执确认。M6 缺口未知时禁止新增，并在已有退出授权内保护已知存量。

## 4.5 同截点资金及风险凭证 `allocation`

沿用共同封套，另绑定 `native_digest=fingerprint(native)`、`native_at=native.observed_at`。4.5 资格确认时间不得早于原生快照。金额为十进制字符串，无数值、源时点或口径证据即保持未知。

|字段|含义|
|---|---|
|`capital_basis`、`capital_complete`、`opening_evidence_sha256`|必须为 `QUALIFIED_EXTERNAL_NET_CONTRIBUTIONS`、完整资格、绑定唯一核准期初的私有证据摘要|
|`capital_events`|复用 CapitalMovement 字段 `event_ref/kind/amount/effective_at/settled`；唯一正式期初，净外部入金/提款；已清且不晚于统一截点。内部移动、收益、费用及 Earn 归属不计本金|
|`shared_sleeves`、`shared_settled`、`settled_complete`|仅可共享且已清的 Spot/Earn/UM，各自不超过原生钱包，三者总和严格等于共享账。长期配置、手工及未清款不入|
|`m6_reserved`、`withheld`、`m6_gap`、`m6_pending`|先扣 M6 现有占用，再扣独立的其他保留，只扣一次。M6 实际缺口大于零或未知、已有未决资金时暂停新增|
|`occupied_s2`、`risk_passed`|与 4.1 同币集合，预算保留额不得低估，禁止重复扣除。风险结论以相同口径的正式结果为准|

投影结果为现有 `prepare_batch` 关键字集合及 `owner_evidence`。输出的本金 P 和可调度额分别计算。后者按已清共享额减 `m6_reserved` 与 `withheld` 后再受获准上限约束；90% 及本策略已有预留由原计划层扣除。凭证摘要、方法与截点绑定到计划资金指纹。联调用 `bind_entry_reader` 连接 `authority_read(owner, now)`、`native_read(owner, authority)`、`allocation_read(owner, authority, native)` 和 `signal_read(decision, now)`。默认关闭不读取新增风险凭证。该工厂不加到现役启动入口。

## 调度、钱包和 4.0 复核

- 钱包 `observe(owner,intent)` 仍使用同一 10 秒窗口内同所有者、授权、机会的真实已清 USDT 快照。字段 `owner/authority/sample_id/asset/observed/settled/m6_gap/m6_pending/inflight`，以及 `owned_free_um/owned_free_spot/owned_earn/redeem_quota/transfer_cap/authority_expires`，回流另需 `flat_reconciled`。必须按原资金授权、关联原生唯一标识并回读账实。不因余额静态相同而解除待清状态。
- 4.0 复跑原隔离停止/保护/结果未知用例，新增 `S2_SOURCE_OR_LEDGER_UNAVAILABLE`。状态输出 `component/code/severity`，无账户、委托、金额或凭据。授权的现有告警渠道绑定和收件验收待 PM，隔离测试使用记录器。
- 当前 4.5 正式期初与 M6 占用缺证时，输出缺证并保持关闭。无账户配置、资金动作、测试订单或生产部署授权在此接口签发。

- 调度将同一状态接收器传入完整运行周期。保护失败先留告警，即使当步只撤剩余入场单且撤单成功；普通撤单不会报保护失败。事件进入现有服务日志，亦可转交已授权的 4.0 接收器。隔离回归核查了日志与回调。生产接收器是否绑定及实际收件仍需独立验收。

- 后台仅在现有私域 SQLite 启动分支且 `WEALTHPILOT_S2_SCHEDULER_ENABLED=1` 时尝试注册。宿主必须预绑定 `app.state.s2_private_runtime`，同时提供 `tick(status=...)` 和现有授权接收器 `health(event)`。配置缺项时留 `HOST_BINDING_UNAVAILABLE` 并跳过本策略，M6/Earn 沿原路径。该开关只允许注册恢复周期，新增交易仍由原授权和资金门禁决定。线上尚未提供经核验的宿主绑定或外部收件回执。

- 私域宿主用 [assemble_runtime](../../backend/services/action/s2_host.py) 将原执行适配器、原 Owner 输入、对账事实和既有告警接收器装配为上述对象。受控量化凭据来源和已批准 CONNECT 的实时可达资格由原 Owner 读取器逐次提供，缺证时不触碰原生执行适配器或资金读取器；执行仍复核原授权。恢复已认领但未确认的订单先沿原生 GET 查询，受影响样本本轮不再推进写操作；仍无法核实时报告 `PROTECTION_RECONCILIATION_BLOCKED`。同样本仅有资金认领未决时，只允许对已证实的存量空头按原门禁加保护或紧急平仓，资金仍只走原 Owner 的查证入口。

- 按 [#304 PO 裁决](https://github.com/song-buaa/WealthPilot/issues/304#issuecomment-8026653792)，固定公网 IP 与 IP 白名单不再作为资格字段。带旧网络元数据的快照仍须提供当期 CONNECT 可达及地区/产品资格，单凭旧字段无法准入。现役 M6 路径和权限沿用原配置。

- 按 [#304 PO 同 Key 裁决](https://github.com/song-buaa/WealthPilot/issues/304#issuecomment-8026681833)，本策略复用现有受控 BTC/M6 量化来源。宿主须复用原私域配置引用，不复制凭据、不使用普通账户读取 Key。本策略与 M6 的个案授权、账本、资金占用及委托归属继续独立；共享凭据的实际权限不等于本策略操作授权。

- 私域宿主在生命周期开始前可显式调用 [bind_quant_runtime](../../backend/services/action/s2_host.py)，默认关闭时不读配置、不绑定任务。显式启用才经 BTC/M6 原配置读取函数取得同户凭据和原 CONNECT，并把既有 4.0 接收回调交给原调度。该函数不会启动任务或获取执行权限。原 M6 writer 的独立启用和账本门禁照常生效。
- 每次进入原开仓窗口，先确认本策略正式个案及动态资金，之后才读取信号。期初、M6 优先缺口或可用预算未具资格时退出；信号读取跨过证据有效期时拒绝。此顺序不改变已授权存量的原保护恢复路径。部署需在私域装配实际 Owner 读取器、资金及授权回执和现役告警接收器，隔离接收回执不作生产收件验收。

## R03 手动预置增量

按 [PO 固定输入](https://github.com/song-buaa/WealthPilot-Delivery/issues/27#issuecomment-8028125540)，单独个案采用 funding_mode=MANUAL_PREFUND、source=MANUAL_PREFUNDED_UM_USDT、明确正数 cap_usdt。仅允许 OPEN_SHORT / PROTECT / CANCEL_OWN / CLOSE_SHORT。原缺省模式和自动双向权限解读继续兼容，账户现有通用划转关闭不代表获得任何写授权。手动模式需确认通用划转仍关闭。

- 4.1 在同户原生快照给 um_available（扣完券商占用后的 U 本位已清可用 USDT）。4.5 在绑定该快照摘要的已结算分袋给 shared_sleeves.um（归属本策略的严格上界，含已在预算内的自有预留）与 prefund_settlement_sha256（实际已清、归属及划付凭据）。Spot/Earn 仅参与已审共享池计算，不能直接作合约资金。原现货挂单只有实际终态和解冻款复核后可调整分袋，不另计一次外部入金。收益、未清资金和其他所有者资金排除。
- 手动模式总预算取 105 USDT、正式授权、扣除 M6 和其他保留后的共享资金、本策略已清合约分袋四者最小值。适用原 90% 缓冲及现有占用扣减一次，行业格点前再受原生已扣占用的可用余额限制。执行前仍须从钱包 Owner 读同户、同机会、同个案并带 MANUAL_PREFUND 的新鲜凭证，且实际归属本策略的合约净可用够付约束费用。没有真实到账证据时不填可用额。105 是上限，不能作为授权金额或余额。
- M6 月初保护窗口、正缺口、缺口未知及资金未决停新增，区分 M6_PRIORITY 与需人工回收检查的 PREFUND_M6_MANUAL_REVIEW。合格原存量继续保护、撤其余单与按原风险退出，不为回款凭空发起强制资金腿。平仓核销后资金留 U 本位，仍沿原终态证据解除占用，不自动回流。无自动申赎、转入、补款或转出。正式接收器实收、资金和签发另验。
- 4.1 存量读取器在终态时附 order_reconciliation 原生证据，须与 position 同时间、同样本和同终态，含原 client_id/native_ref、owner、asset，明确 terminal、reconciled、flat、remaining=0、history_complete 和 no_siblings。只有原观测门禁及此证据均真实时，沿原 durable RECONCILED 结清入场认领，当前轮不补单，下个合格决策时点释放席位。缺证告警并保留占用，资金留 U 本位。

## R03 实际 M6 优先与已清内部调拨

按 [PO 补充决定](https://github.com/song-buaa/WealthPilot-Delivery/issues/27#issuecomment-8029201816)，首次核额可在月前进行。4.5 可在同截点、当前保留齐备时提供 m6_gap_status=NOT_DUE，与当前资金缺证分开。原月初窗口、正缺口和未决停新增。4.1 的 non_s2_um_excluded=true 要有原生资金、挂单和持仓隔离证据，未知或未剥离的外部仓及赠金不能进入本策略分袋。

4.5 可提供 s2_idle_returnable_usdt，须已清、无本策略占用，且不超过该户实际可用额和本策略分袋。提示金额取已证正缺口、无占用的可转闲资与正式上限三者最小值，只提示本人处理。真实缺口未知时使用 PREFUND_M6_GAP_UNKNOWN，且无金额。回收提示同一调度进程只提示一次，确认缺口清零后允许再次提示。原说明的三字段状态适用于其他事件。进程重启及真实收件未验。

M6 复用现有分页查询、同户身份和三钱包精确对账。仅数字划转号、USDT、CONFIRMED、MAIN_UMFUTURE 或 UMFUTURE_MAIN 与 Owner 凭证对应时消费。[Binance Universal Transfer History](https://developers.binance.com/en/docs/catalog/core-trading-wallet/api/rest-api/asset#query-user-universal-transfer-history-user_data)

Owner 候选输入为 SQLite 合同相邻的 0600 s2-m6-prefund-settlements.json。封套字段是 schema=wp.s2.m6-prefund-settlements.v1、owner=[portfolio_id, account]、proofs。每条由 4.1、4.5 核实，提供 native_ref、owner、asset=USDT、operation、amount、opening_at、closing_at、before/after 的 spot/um/earn、status=SETTLED、history_complete=true、other_activity=false、funding_mode=MANUAL_PREFUND、attribution=S2_ONLY，以及 native_receipt_sha256 和 allocation_receipt_sha256。文件和原件保留私域，按原 Owner 流程安装。当前未安装。

已证划出减少现货、已证划回增加现货，同一原生编号只计一次，未回净额不得为负或大于 105。未回额只用于还原 M6 原策略目标。订单仍按实际现货现金、原费用及最小额和 ACTIVE 风控裁剪。原信号确实要求的减仓保留。未签发的外部分袋、不守恒和未决划转拒绝。只有实到账清算的合格新增本金改变 M6 本金。Earn 收益与内部调拨排除。隔离证据不作为真实划转、启用、成交或收件验收。

## R03 启用接线与外部保证金

手动模式中，4.1 的同截点原生封套须附完整的非本策略活动仓列表 non_s2_um_positions。原生查询完整且确无外部活动仓时使用空列表。每条外部仓包含 symbol、margin_type、auto_add_margin、isolated_wallet_usdt。现有 non_s2_um_excluded 仍须证明外部资金、占用和普通及条件单均已剥离。活动全仓、自动补充逐仓保证金、未知保证金模式或缺原生逐仓钱包余额都不能作为已隔离资金。已有逐仓且未启用自动补仓的其他标的可以保留，在同标的有外部仓时不新增本策略仓位。当前读到的黄金全仓与同 U 本位钱包耦合，因此本策略资格仍未通过。既有仓位不由本策略接管，不要求追溯活动来源，也不以强平或改保证金模式为恢复操作。[Binance 保证金模式限制](https://developers.binance.com/en/docs/products/derivatives-trading-usds-futures/error-code#-4048-there_exists_quantity)

宿主复用原 Uvicorn 入口和 bind_quant_runtime，在 lifespan 前交入真实 Owner 回调。未提供归属、已清资金、原生仓单与保护事实、冻结信号和授权的组合不得启用。冻结 R3.6 detector 要求 TA-Lib 0.7.0，应由原有固定指标环境生成并提供符合真实收盘时点的信号证据。通用后端现有 <0.7 的指标约束继续适用，历史重放和纸盘计划无实盘资格。候选开仓前可将现有本策略注册开关置 OFF 作为回退；若已有本策略委托或持仓，由 PM 关新增并保留原保护、退出和对账的私域绑定，核销完成后再撤调度。4.0 合格的实收证据仍由批准的既有接收端单独记录。

### 冻结指标进程交接

原冻结指标进程可将已核准的前序小时序列（更新缓存前保留）与原始分钟捕获回执交给 [publish_frozen_input](../../backend/services/action/s2_signal_input.py)。它复用原分钟重建、两分钟后的发布窗和冻结算法。输入按标的保存各自的捕获时钟与分钟 SHA；在私域所有者 0700 目录用 0600 文件原子发布，每个决策小时只保留第一份。原始行情与已核前序保留在数据 Owner 一侧备查。

后端通过原 signal_read 回调使用 read_frozen_input，只读当下派单分钟对应的确切文件，拒绝错时钟、错方法、哈希不符或外部标的。同一宿主的信号目录应只给指定运行用户；内容摘要用于完整性检查。正式宿主仍由 Owner 提供绑定及现有告警接收器。历史回放、模拟盘计划以及本地告警回调都不能替代自然信号、正式授权或外部实收。

### P0 只读自然时钟

#349 保留原冻结方法。观察进程 hard_fault 与小时行情计算分别留证。WEALTHPILOT_S2_OBSERVE_ONLY=1 且执行调度关闭时，在原私域调度器注册[输入观察](../../backend/services/action/s2_observation.py)，默认关闭。沿用 R36 更新的 721 小时缓存，在 UTC 每小时第 1 分 05 秒截取前序，第 2 分用原分钟回执和原 TA-Lib 0.7.0 环境计算并原子发布，第 3 分 05 秒后端读回。全覆盖且无形态才记 NO_SETUP，缺失、过时及覆盖不全均 UNKNOWN。STREAM_UNQUALIFIED 单独反映实时簿异常，观察结果不授予执行资格。

观察目录 ~/Library/WealthPilotS8/s2-observe 限原用户 0700，交接文件 0600。目录只用于观察，禁止与交易信号目录混用。宿主记录小时、覆盖和候选数。子进程仅读已有行情与固定方法，不接入交易回调，不继承宿主账户环境变量。原 R36 文件及账本保持原样。由 PM 串行保护发布，回退时移除只读标志并按原流程恢复。告警实收、正式资金和个案各自独立核验。

### R03 私有观察读回

在 #355 观察分支注册原 cron。由现有 ASGI 的 `bind_observation` 提供 `signal_read`（21 项同窗、健康新鲜 15 秒内、双路、连续 60 秒和预热完成）及 `authority_read`（同户、现役 Policy、短向资格、独立时限个案及手动额度）。只有当小时 +03 分合格结果才进入读取；缺样本、流故障和个案拒绝各自留本地日志。纸盘历史费用、资产和挂账不构成真实风险、可用资金或授权。信号缺失和流异常复用 4.0 原事件；本机收录不表示外部已签收。关闭态不读交易密钥、不产生执行回调、不加载原生适配或账户写服务。独立执行开关和正式绑定的权限维持原样，实际生产候选放行需另验 4.1/4.5 同截点、保护和恢复等资格。

### Round 03 · #304 同钟只读复核

4.4 在原观察任务读取当前账户范围内已有本策略日志。已认领但未知的结果只提示查询，绝不在观察路径调用会追加日志的恢复器。已接收持仓须由独立归属证据、完整成交、原生单与保护腿逐笔对应。退出成交或未决子单须另外对清。告警沿原 report_state 的本地日志投影，隔离回执只用于测试。

空簿路径沿 4.3 个案、4.1 同批只读账户与历史、4.5 资金归属及 M6 优先检查。在宿主显式提供覆盖、风险、同户只读历史和持仓事实之前保留拒绝。通过仅表示输入可读，执行 OFF。未注册订单消费者，未启用真实资金。
仅原手动预置可读 PO 限定单笔的链路凭证，由 PM 在私域核原生身份和双腿；私件缺失即拒绝。该笔收益与残差单独排除，独立在途、M6 月初优先权和实际已清合约归属继续核实。原 M6 日志和自动资金路径保留。不得以此替代到账、发起划转或重发申购。

### R03 私域宿主消费和恢复 · 缺原件保持未绑定

沿原 backend.main lifespan 的唯一调度注册点，先检查 PM 受控运行服务及实例身份，再调用 bind_quant_runtime。观察态维持独立，无权限时不得向执行端补默认。沿用原 4.1 账户与产品事实、4.3 时效个案、4.5 本人同户已清风险及原本地白名单收件。手动范围只读资金，不创建资金写者。原有订单未知只查，原仓先恢复，恢复需同链精确归属及可核步长；现有风险不随开仓暂停而消失，未证子腿与费用不作结清。真实交易需独立权限和 PM 正式运行事实，OFF 签收不得代替。

私域宿主成功安装后与观察态共用 UTC 每小时 01:05 的唯一输入生成任务。执行端沿原 03:00–04:00 分钟窗口读取当小时冻结文件，缺失、过期或流异常时拒绝新增。观察态另有 03:05 只读检查。两模式互斥，关态保持原样。

### #304 R03 手动预置产品确认

PO 已确认当前本人同户产品资格及已开通合约。本案不要求持有人提供截图、客服信或另签声明。旧 v1 证据格式保留。v2 明列两种来源，持有人对本人适用资格的确认与同户场所技术回执独立。账户接口不能推断属地，不把技术响应标为交易所出具的法律或地域结论。明确的限制、拒绝、矛盾或未确认不予放行。

PM 独立复核受控私域的本人原文（含资格确认和本次手动授权）、条款、官方 GET 原字节及适用范围，审查记录与原文分别留摘要，沿原发布环境固定元数据指纹；不接收 Web、策略或调用者传入的放行标志。复用原配置和权限，使用同一批身份、权限、合约账户、标的配置与市场规则，严格绑定同案、账户、现行政策、方法、有效期和全部冻结标的。任何个案变化均须重核。实时账户与市场拒绝、禁交易、不可达或配置冲突仍按原链路阻止开仓。变更不启用调度，不形成已到账凭证，不为开仓或交易动作单独授权。撤销按原个案停新增、保留原保护和对账。

### 首次保护读取

仅私域手动预置宿主区分从未尝试的保护腿与保护失败。未成交限价单须原生挂单、成交历史与零持仓同时吻合。已成交只在逐笔成交、唯一逐仓空头与挂单完全对应时沿原先止损后止盈次序处理。观察态保留缺保护告警。已尝试失败、歧义、挂账或触发子单禁止按首次保护重试。触发、退出成交及费用未核对时保留查询锁。

### Astar 本人 Telegram 通知（4.4）

整点开仓检查内的短暂资料缺失与自行恢复合并为一次结果，最迟在该分钟结束后的下一次正常巡检发送。未决委托、保护异常、停机和真实持仓变化即时报告，有新风险或需要解除先前的紧急提醒时另报。仅按本策略原账投影标的和结果，区分本机未发、交易所拒绝、未成交和结果未知。费用、账面资金与其他持仓不从无挂单推断。事件编号留在私域去重；告警只读，不授予交易权限。

### #304 · R07 修订三 资金步骤核对

4.4 牵头，复用 [#401](https://github.com/song-buaa/WealthPilot/pull/401) 的预演、原同户 S2 资金日志及 M6 锁；[原时钟下的下一步核对](../../backend/services/action/s2_wallet_roll.py)只能读。未向原交易宿主注册额外调度、授权或写入。原始腿的归属与顺序必须由既有本地唯一键、同一信号、同一户和原生记录重放，不能用余额增量或成功受理推定任何到账。逐步核算只输出动作及金额；合约足额后也不产生入场命令。

1. 仅消费原冻结整点信号，交易窗为决策小时第 180 秒（含）至 240 秒（不含）。使用同户 4.1、4.5 同批新截面，复读授权与检测结果，账本有变化时本轮作废。M6 优先，未决和未知只查询。没有新信号不新取全账户切面。
2. 复用 4.1 现有同批权益、现货、U 本位、活期和 4.5 归属，按美元稳定币 USDT 原精度核对。每段完整原生历史只有一笔匹配，核操作、产品、原生号、时点及去重，两腿精确守恒、第三钱包必须不变。申赎按原 Earn 收付审核。相邻截面不同、报酬混入、自有权益与原已清不符或缺页均阻断。不追加本金。
3. 超时、重启、已受理未核清只查；过时信号禁止追补。回流以原已清空仓、实际费用和资金费结清、保证金释放、无活跃需求凭据为准。未清失败和资金在途不自动跨过。人工预置路径、保护退出、M6 优先与原 Earn 批准不变。独立角色只读预检不会授予任何执行权限。
4. 现场启用前必须核准独立权限、有效个案和原宿主接线，同一笔内部流水能贯通现有 M6 / Earn / S2 三方，未挂资金写者。不凭隔离验证报告授予生产资格，实际到账及新旧保护分别验收。

5. 独立角色安装时的成功回执不作未来权限。原预演入口 `s2_wallet_roll.readiness` 只在原有整点候选、无在途且原个案、地域、原账资格同时有效时做同户 GET 复读。沿用原自然窗口和十秒资金时效，核验前、中、后冻结信号必须相同。遇到信号更换后又恢复、任一时点过期、账本变化、密钥被替换、额外权限或身份不符均拒绝。权限回读和原生资金核对只出建议，不复用为入场许可。绑定原个案及修订三摘要只作核对，原到期、撤销、暂停及风险边界继续有效。核准资金角色不代表已有 Earn 权限或已完整回款。此检查不注册定时任务，无实际划转和下单写者。

### #304 · R07.3 同一 Quant 在权限切换前后连续读取

按本人最新选择，原量化凭证复用优先。原 Quant 的「允许万向划转」关闭、开启、再关闭三种变化均保留原人工预置订单路径。原 Quant 同户的公开核对字段来自原同批 API 权限 GET，真实布尔值穿透 4.1、4.5 及 4.4。万向划转开启仅允许匹配宿主现役 Quant、当前独立个案、同户原始权限的组合。保留不限 IP；同一交易授权、同一预置上限、止损止盈与撤销退出沿旧合同。拒绝提现、内部转账、未知额外权限、位冲突、授权失效及非同户。

原[资金就绪预检](../../backend/services/action/s2_wallet_roll.py)在同一原生证据批次内核对。存在已核准的万向划转能力时直接复用 Quant，未开启且另有隔离凭据时仍用 #402。仅做预演，不启动资金执行。无资金角色、原账不合格、优先需求未清、时点已失效均无新增资金动作。密钥权限与实际划转授权、自然到账分别核对，禁止将预演当作划转或订单。回退受保护前版前先核现役权限与恢复路径，保护退出独立优先。

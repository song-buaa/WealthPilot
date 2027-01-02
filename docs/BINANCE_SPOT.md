# Binance Spot 只读账户接入

状态：原PR #133已集成；生产Owner已确认网络/TLS/签名、环境加载、Key只读权限及UID预检。本次兼容候选基于d89b32226da83689f97f6f96c90def5a0ee95069，仅隔离修复权限组误判、USD现金和未知资产partial；不重复真实预检，不迁移/部署/同步。不提供交易或资金操作。

## 登记钱包估值

WP-286 R03 起，已登记 Binance 账户的原手动、分析和每日同步执行同一估值。下文早期仅覆盖 Spot 及仅观察 Earn 的限制适用于旧 Run，原冻结及历史收据按原版本读取。

- 在原 UID 同一只读客户端首尾校验 Spot 库存。复用原 Simple Earn 分页和定时只读观察，通过钱包目录明细与产品唯一身份交叉核对。目录展示最多相差一个末位单位时记录差额，按产品 totalAmount 计量。LD 凭证、累计或预计奖励均不另加。其余钱包正值、在途、冲突、限流或权限未知导致拒绝本次发布，保留原时钟与最近有效数据。
- 仅 GET，新增同户钱包目录 needBalanceDetail=true 及 USDⓈ-M 账户原生权益读回。当前只支持 USDT 单币保证金，核对钱包余额加未实现损益等于 marginBalance。保证金占用、可用额度和名义本金不另加。目录其他钱包需证实为空。源时刻未明保留 UNKNOWN，最长 60 秒观察区间标 API 接收时间。
- 现有 Position 按账户、Run 和原币计一次。可用量只取 Spot free。原始钱包分量在原 Run 和快照，钱包所在位置不能证明策略归属。BTC/USDC 等用原生 USDT 成交价，再沿原批准 USDT 约定与 FX 折算。缺价保留数量、原因和旧值边界。USDC 合格报价可证明登记资产价值，分类未核仍保持 UNKNOWN。
- 既有同步状态、全量/指定账户持仓、财富总览及可投资分母沿原来源。明细只用同步状态返回的 account_ref。旧 Spot 范围收益不能替代账户收益；申赎和同户划转为内部变动，已确认有唯一身份的到账奖励沿原事件消费。缺少期间完整证据保留 UNKNOWN。
- 验收沿现有北京时间 22:00 调度，逐日核对 cron 的状态、同户同批钱包范围、原币合计、价格与折算、凭证排除、持仓/分母/财富/期间输入。七个完整自然日连续合格才可交独立复验，失败、缺日或缺证重新累计，手动验证仅作阶段证据。

## 复用与最小差量

| 状态 | 权威入口 | 本次差量 |
|---|---|---|
| EXISTING | restricted_sync / SyncExecutor / Repository / PositionUpsertService | 原 claim/fence、事务、Owner、Last-good、手动入口及每天22:00北京时间调度；Binance默认不启用，启用后周末同样执行 |
| EXTEND | broker_sync/binance | 标准库 GET/HMAC 客户端、UID绑定、Spot余额及BTCUSDT成交分页；无重型SDK或独立scheduler |
| EXTEND | Classification / FXService / U0/U1 / 原Web与MCP | BTC=CRYPTO/ALTERNATIVE；USD走原生现金，USDT保留原币并用批准的美元等值约定消费原USD/CNY FX；其他资产的分类沿原Owner，无法证明仍UNKNOWN；未估值数量保留于原Run |
| FIX | 原快照/B2/持仓聚合 | 成本和盈亏允许UNKNOWN，外部成交复用B2，不伪造本地下单；原消费端显示UNKNOWN而非0 |
| EXTEND | 原B3/C | 严格识别Binance BTC现货，仍要求原Owner BTC覆盖证明；不签发Owner、不改变ACTIVE政策、阈值或正式分母资格 |

## 身份、覆盖和时间

账户余额标识接受 1–20 位 ASCII 大写字母或数字，或 1–20 个 CJK 基本区汉字（U+4E00–U+9FFF），按原字符串判重。交易对和成交手续费继续使用原 ASCII 规则。其他资产的明确零余额保留在原 Run 库存证据中，无需查询报价。非零中文标识保留数量和原身份，走 UNKNOWN/partial，无交易对请求。余额校验失败时，失败 Run 的 `balance_validation_error` 记录零基行索引、字段、类型与失败谓词，不记录原值。

`BINANCE_UID`为稳定账户身份；Portfolio由原`portfolio_scope()`（共享库合同/原Portfolio配置及Owner）解析，并由原Repository拒绝跨Portfolio账户冲突，不另配Binance专属portfolio_id；API Key轮换不变更账户/Position身份。`GET /api/v3/account` 必须返回相同UID、accountType=SPOT及显式BTC/USDT余额行，且不存在重复资产。请求明确 `omitZeroBalances=false`。`quantity=free+locked`，`available_quantity=free`，原始free/locked在原快照raw保存；二者不拆成两份资产。

账户permissions是交易资格组（如TRD_GRP_236），不是API Key权限，不要求包含字面SPOT，也不从canTrade/permissions推导Key可写。既有只读Key预检及应用GET白名单不变。身份失败脱敏区分BINANCE_ACCOUNT_RESPONSE_INVALID、BINANCE_UID_MISSING、BINANCE_UID_MISMATCH、BINANCE_ACCOUNT_TYPE_NOT_SPOT，不输出UID或密钥。

BTC/USDT可明确为0；USD存在时按独立原币现金保存free、locked及总量，包括明确0，不与USDT合并。空响应、缺少核心余额行、账户不符、重复资产、非法数值仍拒绝并保留Last-good。其他非零资产不因代码未知拒绝整批：原aggTrades只读端点最多补8个USDT计价、带真实成交T的可靠报价；超预算/缺报价/超出持仓精度的数量保存在原Run的unvalued_assets，估值UNKNOWN/NULL，发布complete=false。其他资产不增加历史成交、研究或交易能力。

复用原observed_rows短事务发布：不删除未覆盖行，其他未能重估资产保留其原有效估值。已核实的 BTC 余额遇到报价失败时，同批更新 BTC 数量及交易现金，BTC 当前价格及价值存为 NULL。原 Run 保留精确 free/locked/total 与原因，数值必填的历史估值快照不生成缺报价行。上次已知资产本次未返回时，也记录缺证而不推断0。完整来源明确归零后按原机制处理。原始余额（包括0）保存在同一Run的balance_inventory，无需新表或额外nullable列。未知资产不伪造market_value=0的Position，而通过原Run收据、原Web总览/同步卡、MCP及U1质量清单显示数量和UNKNOWN；其他未知资产的既有Position保留已知/Last-good估值。总额明确是已记录估值小计，不代表完整账户现值。新来源恢复后，原最新成功Run替换缺口投影，无第二套账本。Funding/Earn/Margin/Futures未查询，仍不声称全钱包覆盖。

账户HTTP响应本地接收时间与原始 `updateTime` 分别保存；后者不等于持仓/现金有效时间，`positions_as_of`、`cash_as_of`保持UNKNOWN。BTC价格取官方 `aggTrades` 的最新成交p/T，最多300秒且拒绝未来时点，明确last_trade，不声称LIVE bid/ask或可交易报价。按24/7估值，不套用股票周末休市。BTC/USDT/USD沿原8位持仓精度；其他资产超精度时保留原始数量、估值UNKNOWN，不四舍五入。每份有效报价时点独立保留，不能把新BTC时点套到其他保留的旧持仓。时效校验使用同次请求已校准的 Binance serverTime 偏移量，保留 0–300 秒边界及原始成交 T。

## 估值、成本及费用

原币USD现金人民币市值 = USD总量 × 原FXService USD/CNY；复用cash_position、原Classification和现金身份，不套用USDT约定。USD/USDT的FX及资产分别保存，不覆盖、不重复。

BTC人民币市值 = BTC总量 × BTCUSDT成交价 × 1 USD等值/USDT × 原FXService USD/CNY。USDT原始资产、数量及原币仍是USDT，不改写成真实USD现金，不并入其他账户。FX的rate/date/source/quality和估值约定随Run保存；缺少有效汇率时拒绝发布，现有陈旧/质量规则不放宽。

USDT=USD为批准的估值约定，非兑付或真实美元资金证明。一个最小USDCUSDT公开参考只用于披露已观察到的相对偏离：超过1%标记 `USDT_RELATIVE_STABLECOIN_DEVIATION`，参考不可用标记UNKNOWN；不据此声称USDT实际美元兑付合格。418/429立即停止向 Binance 发出后续请求并保留 Retry-After。账户余额尚未验真时同步失败并保留 Last-good，验真后的行情或成交历史限流按受限证据发布该批库存。

BTC首次纳管成本、转入与期初库存未证，因此Position、原快照、Web、MCP、汇总均保持NULL/UNKNOWN。USDT按单位1的估值约定展示零估值差，不声称实际投资收益。BTCUSDT成交从fromId=0开始、每页1000、游标max(id)+1，每次最多10页，超限拒绝而不伪称完整；下一次按原B2中已保存trade ID增量。稳定身份为portfolio + UID + pair + trade ID，保留UTC毫秒、方向、数量、价格、成交额、原手续费资产与金额。库存按BTC扣费调整，USDT扣费按批准等值约定处理，其他手续费币种无可靠换算保持UNKNOWN。成交币种USD为B2估值层约定，原始quote_asset=USDT、quote_quantity及约定明确保留，非真实USD交割。

仅有myTrades不证明转入、兑换、期初或完整历史。B2覆盖始终partial；税费缺证及成本未知不会生成盈亏。行情和成交历史来源失败分别记录。历史读取不完整时不推进成交游标，已核实余额仍可发布；可靠成交与 Snapshot/Position 仍在原受 fence 保护的同一事务发布，写入失败整体回滚。原LEGACY纪律消费者遇UNKNOWN成本明确受限，不以零回撤代入；ACTIVE政策规则不变。Binance没有交易Adapter，读取不能获得交易权限。

BTC 缺报价时使用 Position 已有 nullable 列。本次没有迁移。切换期间所有读取该表的在线组件须使用兼容 NULL 的版本，再运行正式同步。若缺报价的 Position 已提交，回退前确认目标制品能处理该行；避免让旧版汇总直接读取 NULL 市值或用旧库覆盖已提交的新事实。

## Schema及生产迁移边界

未新增表、列或依赖。仅将 `position_snapshots.avg_cost/cost_basis/unrealized_pnl/unrealized_pnl_pct` 四列NOT NULL放宽为nullable；原Position成本/P&L字段已可空。其余券商写入及原数据不变。

复用 `scripts/migrate_b0_safety.py --stage binance` 的原plan/apply/verify、备份、schema digest、Inventory/CAS、停写门禁与contract切换，SQLite事务内重建原表并逐值复制和重建原索引。触发器、入向外键、混合Schema或冲突临时表拒绝，需人工Review。运行时只verify，不自动DDL。必须先在生产一致性副本演练、验证行级指纹/外键/完整性及原U0/B2回归，再单独批准生产迁移。旧业务仍兼容放宽约束；若已经写入NULL，不能直接回滚到假定成本必填的旧应用。

## API Key一次性准备（由用户在本机操作）

1. Binance官方账户「API Management」创建系统生成HMAC Key，名称建议 `WealthPilot-ReadOnly`。仅Enable Reading；关闭Spot/Margin交易、Futures、提现、内部划转及其他写权限。账户返回canTrade/permissions不是API Key权限证明，须独立核对Key管理页。
2. 复用现有私有`.env`及原启动环境加载机制，由用户在本机填写以下三项；不新建独立凭据文件或加载器。下例仅变量名，真实值不得发Chat或上传Git：

   ```dotenv
   BINANCE_UID=
   BINANCE_API_KEY=
   BINANCE_API_SECRET=
   ```

   原`backend.main`经`load_project_environment()`加载已有`.env`；Adapter只消费已加载环境，不自行寻找/打开`.env`。空shell变量与Tiger一样让位给`.env`，有效运行环境变量优先。沿原私有配置Owner、受保护位置和文件权限管理，既有Portfolio选择与账户隔离不变。离线校验仅输出PASS/稳定错误码，禁止打印配置对象字典、认证URL、签名或Secret。缺少任一值返回`BINANCE_NOT_CONFIGURED`，格式非法返回脱敏`BINANCE_CONFIGURATION_INVALID`。
3. Product Owner已确认当前只读Key不设IP限制，固定IP白名单不是上线前置条件；以后若自行启用，沿官方Key管理处理。默认直接连接官方 `https://api.binance.com:443`，忽略系统和通用代理变量。只有确认账户、设备实际所在地和既有出口符合适用的 Binance 服务规则时，才可在已受保护的运行配置中设置 `BINANCE_HTTPS_CONNECT_PORT` 为现有 `127.0.0.1` HTTP CONNECT 监听端口（1–65535）。此选项仅作用于 Binance，禁止使用匿名代理、TLS 解密代理或用来规避访问限制。CONNECT 仅发送官方目标地址，完成端到端 TLS 校验后才发送 API 请求；失败时保持原错误处理，不切换出口、不跟随重定向。发布前在服务身份下用选定路径验证公开时间接口，再按原授权验证只读账户。
4. 保持`WEALTHPILOT_ENABLED_SYNC_BROKERS`原有效配置，生产未验收前不添加binance。正式授权后在原启用列表追加binance（保留原账户），原Web同步卡/手动触发和每天22:00（含周末）调度共用SyncExecutor，不新建任务。凭据存在不等于同步任务获准启用。
5. 轮换：在原`.env`或现有运行环境安全替换`BINANCE_API_KEY`/`BINANCE_API_SECRET`，保持UID不变，按既有服务环境重载流程由Owner操作；经单独授权验证，再在官方管理页撤销旧Key。泄露时撤销Key并停用原启用列表中的binance，不在聊天处理Secret。


## 首次Mini接入清单（本轮不执行）

- 项目管理核准Draft PR、exact SHA四项CI、独立Review及4.4 BTC消费者合同；按原install-github安装已合并SHA，保留原完整制品。
- 复用已封存的环境、UID及只读权限预检，保留原Portfolio/共享库Owner；不重复独立网络/权限探针，不要求IP白名单，不新增JSON凭据；一致性备份并完成上述显式Schema演练与批准，禁止DDL随启动隐式执行。
- 本候选经批准发布后，另行授权原入口首次正式同步；同步本身仍逐次校验UID与accountType，不重复单独网络/TLS/权限研究。先展示范围（Spot余额、USD/USDT现金、BTCUSDT历史及最多8项其他资产只读报价）、请求预算/成本和停止条件；账户冲突、余额验真失败、所需FX失败仍停止并保留Last-good；已验真的BTC余额遇缺价按数量发布。其他缺报价资产保留数量/UNKNOWN并partial，不删除或覆盖原有效估值。
- 核对真实free/locked/总量、原币、交易ID/手续费、快照/Position/B2原子一致性及Web/MCP读回；首次纳管成本仍UNKNOWN。未授权不能执行生产U1 prepare或Owner签发。
- 4.4业务验收取得来源Run、原始账户覆盖与时间质量、BTC明确现货身份、USDT约定、冻结FX及必要Owner覆盖/养老金去重证据。正式分母不足仍UNKNOWN，不以此次同步成功替代A3资格。
- 验收通过后另行批准调度启用；失败撤销启用并恢复已验证组件，已有真实新事实提交后禁止用旧数据库覆盖并发业务写入；走原定向修正流程。

## 验证入口及官方合同

本次真实兼容定向覆盖TRD_GRP身份、USD/USDT、未知资产数量与partial、原Run/B2事务及Last-good、Web/MCP只读投影。此前配置收口验证原dotenv优先级、脱敏、缺失/非法凭据及原Owner/UID绑定（`backend/core/tests/test_env.py`、`tests/test_binance_spot.py`），不重复浏览器专项或主体业务验收。原合成回归：`tests/test_binance_spot.py`；原U0/B2/B3/C回归；实际React+临时SQLite：`frontend/tests/e2e/binance-spot.spec.ts`。CI仍为原四项。已由生产Owner确认的预检事实不重复研究；本候选的生产迁移、正式同步及自然调度仍待授权验收，Mock不等于生产PASS。

- [官方REST概述及错误/限流](https://developers.binance.com/en/docs/products/spot/rest-api)
- [账户与成交接口](https://developers.binance.com/en/docs/catalog/core-trading-spot-trading/api/rest-api/account)
- [市场成交与价格接口](https://developers.binance.com/en/docs/catalog/core-trading-spot-trading/api/rest-api/market)

### MCP 公开行情路由

BTCUSDT 报价与 1 分钟历史 K 线共用原 Binance 公开客户端。若网络依赖已经验证的本机 CONNECT，在现有 MCP Business Worker 环境白名单或私有 analysis-env 中配置 `BINANCE_HTTPS_CONNECT_PORT`。填原端口值，保持官方域名及 TLS 校验。无此配置时沿用直接连接。公开 client 不消费账户 UID、API Key 或 Secret。发布验收分别检查报价和既有 1 分钟 K 线，保留真实源时间，沿用原缓存与请求预算。

账户同步先验证账户和余额，再读取 BTCUSDT 增量成交，最后读取可选的稳定币参考与资产行情。成交查询一旦收到真实限流就停止同批可选报价请求，保留 Retry-After，不能把历史缺失解释成零成交。行情失败可以继续使用原 partial 数量发布。FX 完全缺失时，原事务回滚并保留 Last-good。BTCUSDT 覆盖只证明该交易对的 Spot 成交，不覆盖其他钱包、资金划转或期初。

### USDT Simple Earn Flexible 只读观察候选（WP-286-USDT-EARN Round 01）

复用原签名GET客户端以及原账户身份校验，仅放行 USDT Flexible list、position、三类 history GET。原自然 Spot 同步成功路径追加独立源观察到原 Run metadata `usdt_flexible_observation`；单次历史窗口最多30天、有界分页，原币及源响应保留于原私域。后台参考入口 `earn.read_reference` 读取已授权账户的观察，旧 Run 显示 Last-good 语义。没有可用源时间时仅记录观察时钟。失败及限流不将 Earn 替换为零，也不否决已验证 Spot；限流停止剩余查询。

本候选不把 Earn 余额当作 Spot 可用现金，不增加证券持仓或改变共享资产分母，也不将原始累计收益、申赎金额推导为外部本金或收益。公开合同、共享统计与 4.7 投影须按原治理另行联合验收；当前真实正持仓/收益/申赎样本缺失，不能宣称相关经济事件资格通过。

Round 02 候选：分页以稳定产品/申赎标识核对页内及跨页重叠；未知奖励身份保留原记录，不按同日同额合并。限流含前置时钟/身份请求，停止剩余可选请求并保留 Spot 既有事实。现有 `get_trade_and_sync_status` 的 `account_sync.earn` 显式分支提供授权账户的 stored USDT Flexible 观察、限定时间窗及缺口、已观察 Spot 原币与 Earn 原币参考、独立 `refresh_quote: true`（只读报价、缓存与退避，默认不访问供应商）。例：`{"request":{"account_sync":{"broker":"binance","earn":{"refresh_quote":true}}}}`。参考原币合计带非同一时刻及内部流待核资格，不能用来替代正式投资分母、交易可用资金或 PeriodInputs。本轮正式收益与共享资产端必须由原专业 Owner 批准；匿名奖励不造经济身份。

当前持仓查询及公开资产汇总遇到已采集但未具备同边界/分类资格的非零 Earn 或采集缺证时，由原 `unvalued_source_assets` 标识 `BINANCE_EARN_VALUATION_RECONCILIATION_REQUIRED`，原 Spot 保持。原币参考余额不静默进入正式组合分母；匿名奖励及实际资金转移未获得完整证据时不自动写历史。合成原币双钱包守恒仅作条件复算，并非正式收益事实。

4.7 决策参考仅从冻结中绑定的同一原账户 Run 读取 Earn，禁止事后回填旧日界。在取得两端独立观察及历史窗时做原币两钱包条件勾稽（与正式 BJT 日界收益资格不同）；任何余额和资金资格冲突保持 UNKNOWN。若活期非零或一端未知，原 Spot 的条件结果仍可单列，组合不能以此代表全账户完整收益。旧无 Earn 观察的冻结和返回默认不变。

### M6 专属 USDT 活期

只读观察、策略资金和现货可用余额分别对账。M6 后端复用现有活动策略凭据及调度，凭据权限、现有挂单和原 BTC 策略窗口不随此功能改变。代码发布后资金功能默认关闭。启用需独立批准。先用 `TRIAL` 模式逐步完成一次申购、终态核对、赎回及终态核对；后台不替试验发起资金请求。核验后才能按独立授权切到 `AUTO`。私有 `m6-earn-authorization.json` 绑定 Portfolio、账户、USDT Flexible 产品、M6 授权摘要、ACTIVE 政策摘要、批准引用、有效窗、单次与总本金限额及 Spot 保留额。现有人工挂单尚在时，仅当原已授权挂单身份、全部锁定金额和独立批准的私有期初快照完全匹配，才可从现货可用余额中扣除保留额后申购，保持原挂单。月度交易日不申购。

买入前使用原风险和费用限额量出必要缺口，赎回前再次检查账户、钱包和授权。交易所受理只取得原生 ID；待同产品原生终态流水和实际两钱包变化勾稽后，原月度窗口内重新获取现货、价格和风控，生成全新订单计划。超窗、身份不符或结果不确定时停在待核，旧请求只查不重发。按账户及机会持久化单次声明，既有本金按 Spot 与已验证 Earn 两桶核对，收益不计作外部本金。停用仅关闭后续资金动作，已提交动作保留查询及对账。

PO 单独明确批准全额闲置模式时，AUTO 授权使用 `sweep_all_idle: true` 与 `expires_at_ms: null`，仍持续校验 ACTIVE 政策、账户、策略归属及既有挂单，撤销文件授权即停止新资金动作。此模式仅使用已核策略闲置现金及交易所额度，锁定资金排除，原月度执行日不申购。赎回终态和实际 Spot 到账必须精确确认。与试验一致的单个 Earn 原生精度单位尾差保留为未分配余额，绝不作为收益或已到账现金。

### M6 原申购的跨期核对与净现金

仅用于原封存双钱包和同户流水能精确重放的那一笔旧申购。按原 recovery 在接受记录后附加一次本金结算，保留原声明、受理、原始期初以及后面的人工赎回。核验区间止于手动赎回前的原生观测，后续手动赎回及合约预置分别验原件，重复或冲突拒绝。历史回执不申报逐笔利息身份。币安受理号、收益汇总、余额相近不能单独通过。原收据和当前口径分别绑定账户、产品、受托资产及批准范围。

资金桥从原始期初重算。历史手工赎回只扣一次理财本金，划至合约只扣一次策略现金，未回金额不作可用现金。实时收益留在理财，已付奖励、本人闪兑和个人转入另验，均不计入 M6 本金或现货买入、闲时申购额度。账户快照保留原值，策略可用现货独立计算；买入只能在原机会窗和风险批准内按净现金缺口筹资，资金额度、现货到账及委托重读、当前策略权限和订单幂等沿原入口。每次使用重新核验当时资金。新未决、凭证改变、缺页、钱包不平、并发变更或过期统一拒绝。旧自然窗口不补，下一自然窗口单独核验。

## 同户合约收益

4.1 的同次账户观察保留 U 本位合约的方向、数量及未实现盈亏。4.7 复用北京日界的原自动收证和重试，日界关闭后用原只读客户端核对已绑定的现货 UID，再读取 [USDⓈ-M 收支](https://developers.binance.com/docs/derivatives/usds-margined-futures/account/rest-api/Get-Income-History) 和 [同户成交](https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/Account-Trade-List)。仅在最近有登记钱包观察且当日缺原件时读取。滚动六天，按收支涉及的合约核对成交，最多十二个合约，单页触顶即拒绝。证据按户和截止日私域排他发布，页面摘要、账户及原件逐次校验。现货已收齐仍可独立重试合约。沿用原最迟出稿及缺证披露。

每日条件估算按冻结的两次实际观察时钟取左开右闭区间。USDT 钱包差额应等于已实现损益、带符号手续费、资金费和同户划转之和。再加两端浮盈之差核净权益。成交按合约与成交号佐证结算，持仓按合约及方向核数量；旧快照只有聚合时披露限制。现货和合约内划须同期、同币、反向、金额一致且唯一，合并抵销。收益归因按原收盘汇率拆分，汇差沿用原口径。合约名义仓位不入净值。滚动观察还要独立核对现货与活期的原币数量、申赎及奖励。错户、未知币种或收支、重复、时钟冲突和无法勾稽时保留缺证。该估算不授予正式本金资格。

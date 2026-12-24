# S8 S2 · 增强版候选的发布边界

关联 [#304](https://github.com/song-buaa/WealthPilot/issues/304)。4.4 牵头，L3。此次交付仅含隔离候选。未注册入口、定时器、网络写入器或凭据回退，生产运行者仍为原 M6/Earn。公开代码仅含调用合同与人工构造的回归数据。原检测源码、冻结参数文件、个人授权及核验原件留在私域。

## 运行合同

- [策略](../../backend/services/action/s2_astar.py) 由原小时级已闭合前缀、已核方法和接收时间生成输入。每小时先核连续性、指标和原始信号；失败、迟到、缺口均跳过。按原样本身份排序；BTC 保留观察，排除执行。一次决策只在首个合格分钟产生预览，不能把遗漏历史当新信号。挂单期限与持仓期限各自计时。费用、滑点、跳空、资金费和强平可能使实际结果超出计划风险。
- [行动时钟](../../backend/services/action/s2_runtime.py) 读取原 4.3 ACTIVE 精确引用，再验独立私有授权、同户身份、逐合约规格、时间、优先级、仓位和风险回执。身份、策略、方案指纹、政策、获批账户、标的、来源、操作范围、有效期和限额须全部一致。长期现货、手工锁定、未到账、其他策略占用和未核归属资金剔除；外部本金按原 M6 事件净额。组合风险未核清则禁新仓。读取结果仅用于本地预览。
- [执行](../../backend/services/action/s2_execution.py) 使用原 SQLite AuditLog、BEGIN IMMEDIATE、客户单号及实际来源凭证。现行 M6 活期只在同户未完成 S2 钱包动作时拒绝第二次占用。超时只查原键；转账以资金历史和三个钱包变动核销。首次或增量成交优先核实止损，再核止盈。触发后撤余单、按自有剩余空头量退出、核平后撤存活保护。断连、未识别回执或非专属仓位触发冻结和告警动作。计划金额不作为到账证据。M6 优先，逐次撤自有挂单并重算，再按缺口处理存量。模拟时间不能替代原 M6 结算时钟。
- 接口生成基于 [USDⓈ-M 对冲模式](https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/New-Order)、[条件委托](https://developers.binance.com/docs/derivatives/usds-margined-futures/trade/rest-api/New-Algo-Order) 和 [钱包划转](https://developers.binance.com/docs/wallet/asset/user-universal-transfer)。仅考虑 SHORT，关闭只能 BUY/SHORT 且不超过最新自有数量。条件保护和普通订单分开恢复。现货 writer 只允许已有现货范围，不能直接把合约路由传给现货 writer。参数演练不证明交易所受理。

## 发布条件与故障处理

1. 4.1 在批准范围内绑定合约账户、逐仓、实际费率、数量/价格/风险限额及完整交易、保护、资金费、转账历史。未获得逐币身份、保护通道或划转资格时暂停。严禁自动修改账户设置。
2. 4.3/4.5 明确独立资金范围、策略本金及上限、共享钱包对账及已锁资金；4.4 绑定独立风险证据，保护 M6 的既有窗口。须先在同一资金归属上打通 M6/Earn 原生入账和合约分账。原 BTC 授权不可扩用。
3. 4.4/4.0 复核异步条件单互斥、断线恢复、保护失败报警及存量退出值守；4.4 绑定原调度和合格实盘回执。当前仅注入隔离回执。未完成真实传输、生产注册及告警送达签收。上述缺项使候选保持 Draft。
4. PM 按准确受验树串行门禁，先备份程序、参数指纹和流水，默认关态预检，核 M6、Earn 和模拟盘。独立个案、产品验收、风险及高风险生产授权分别留证。部署不等于启用；首次自然成交要独立勾稽成交、保护与资金流水。
5. 回滚时先冻结新增，逐笔查原生身份，保留保护及退出责任。确认无未决效果、仓位、关联保护和在途资金，核实守恒后再串行退回前一受验版本。保留最新流水。未平仓或回执未知则冻结并告警，禁止回滚旧账或撤非自有单。

## 离线验证

按仓库 mock 隔离环境运行 `python -B -m pytest -q tests/test_s8_s2_astar.py tests/test_m6_*.py tests/test_s8_m6_monthly.py tests/test_s8_spot_*.py tests/test_policy_short_direction.py tests/test_binance_usdt_earn.py`。禁止从测试启动正式 backend 或向交易所发测试单。无新增公共 MCP、Web UI、数据库和常驻服务。

## Round 02 候选增量

- 按 UTC 决策小时去重检查原观测，单币 K 线接收时间与整张观察快照的落盘时间分开。候选可从逐币原生分钟回执验证摘要、连续性和真实已闭合时间，仍须在实际 120–180 秒内运行检出，在 180–240 秒原候选窗口内消费。历史回放时钟不能作为真实观察凭证。
- [USD-M 原生适配边界](../../backend/services/action/brokers/binance_s2_execution.py) 复用固定 Binance HTTPS CONNECT 与原账本，最小接口为单笔预留、官方签名、普通/条件回执、超时只查及普通订单成交勾稽。撤单先绑定原持久凭据和最新自有状态。以上入口没有调度注册或凭据加载。资金费、条件触发后的成交续查、分账、实时输入及故障报警仍需接到原 Owner。参见 [USD-M 官方交易与查询合同](https://developers.binance.com/en/docs/catalog/core-trading-derivatives-trading-usd-s-m-futures/api/rest-api/trade)。
- 原固定本金上限合同仍可读。仅正式签发的动态范围可使用合格的当前共享余额，不授予自动续期，有限额与动态余额并存时取严。真实分账和独立风控依然是准入事实。

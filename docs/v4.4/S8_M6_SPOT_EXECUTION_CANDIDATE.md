# S8 R3.9B M6 BTCUSDT 现货候选

状态为隔离候选，未注册到生产启动、公共 MCP、OrderPoller 或调度。生产代码的配置开关与单笔审批均默认关闭。原历史研究、模拟账本、M6策略和ACTIVE不变。

## 接线与证据

- 复用 #324 Decimal 下单差额计算；模拟入口继续要求 SIM 身份。现货入口额外需要 M6、月首 UTC 01:00–01:05、及时冻结的信号、当前 Policy 与正式分配凭据。卖出按最坏 BTC 费率预留。
- 原 OrderManager 中的私有 review、claim、dispatch、recover 使用原 AuditLog、OrderRecord、SymbolStrategy、所有权和 epoch、唯一提交键。先提交 UNKNOWN 再一次发送。重启仅按原客户订单号查询；部分成交、费用与累计数量使用 exact Decimal 字符串。新增四个可空 TEXT 列，股票整数无变化。迁移脚本只在隔离数据库执行验证。
- 专用请求适配复用原 4.1 HTTPS CONNECT 与身份验证。GET只读入口公共白名单保持原样；专用写请求限定 BTCUSDT LIMIT GTC 与指定订单。量化 Key/Secret 仅在未来受权运行显式配置下加载。响应不确定、异常或限流先查；无自动重发。
- API 规格见 [Spot REST](https://developers.binance.com/en/docs/products/spot/rest-api)、[Trade](https://developers.binance.com/en/docs/catalog/core-trading-spot-trading/api/rest-api/trade)、[Account](https://developers.binance.com/en/docs/catalog/core-trading-spot-trading/api/rest-api/account)、[Filters](https://developers.binance.com/en/docs/products/spot/filters)。2026-12-23 查阅，测试仿真请求构造，不调用 testOrder 或真实接口。

## 余限与下一步

原只读账户/仓位/挂单的实际消费、Earn 到账与分配的正式凭据、Policy 当前组合分母及潜在敞口、真实 RiskEngine 及原审批客户端接线尚未完成授权验收。当前只支持传入经原 Owner 核验的证据对象，未自行读取真实账户。原 #317 尚未合并，因此不得以 Earn 金额视作可用现金；ACTIVE v10 仍需单独批准 Earn，闲置 USDT 不自动成为稳健投资。

后续高风险审核必须覆盖现有 reader/order poller/scheduler 的实际接线、监控与自动过窗撤单、真实承载账本和标准协议的精确小数投影、全部费用及余额勾稽、非标准订单状态和分页、策略级停止以及真实签名和账户权限的受权只读复验。在这些条件完成前不得启用运行时。停止时禁开新仓、原真实委托的核对和撤单由 Owner 独立授权；备份、迁移和恢复均须受控，不能用旧快照覆盖最新已知成交。当前无正式订单可撤。

# 六账户决策级参考收益

`get_investment_performance` 的无过滤 all/portfolio、`include_broker_reference=true` 可额外返回 `decision_reference`。若无任何新增参考证据则不返回该字段。正式六来源 `portfolio`、`sources`、类别/标的归因、`evidence_digest`、原分页及 `conditional_estimates` 不改变。`decision_reference.evidence_digest` 独立绑定实际期间、正式输入摘要及全部参考数据；跨页使用时核对此指纹。V2日报/周报各实际窗口使用同一投影，并纳入 required_metrics 和证据绑定。旧周报自动留存和年度边界不变。

- `accounts` 固定六来源。两端 `opening`/`closing` 参考值为CNY，含依据、证据引用、分类和资格。`reference_asset_totals` 仅为参考资产，部分合计标PARTIAL。来源若多账户且只取得部分参考，明确部分范围。
- `conditional_estimate` 使用原 `weekly_returns.account_rows/principal/spot_row/returns` 同一 Modified Dietz，独立账户 CNY 净值法，保留已知本金对齐门禁；既有固定 CNY/原生USD估算仍由 `conditional_estimates` 返回。本字段不形成新的六户收益小计，防止未配对转移和币种错配。
- `bank_approximation` 是 PO 批准的常规现金管理利息忽略近似，原币投资收益为0（ESTIMATED），并保留已知活动；本金、FX、Dietz未证仍空。银行/Spot的证券融资及结算项目不适用，不代表资金流已核。
- `gross_price_contributions` 与按现有历史分类的 `gross_category_contributions` 来自原 `weekly_returns.contributions`。每个来源独立判断，两端库存、价格及有据执行/销售桥；账户总收益资格不足不阻断价格参考。毛价格影响不等于实际净利润，不扣重复费用或强制分配差额。未核实的日内往返、转移、公司行动留限制。

保留原主体和六户正式收益资格：缺本金、不完整账户、跨源范围、不可比实际日期和原生收益不得升级为已确认组合收益。所有查询仅消费已保存事实，无市场刷新、历史改写或自动补造。

# 4.7 期间收益计算（C 包）

业务 Owner 4.7 Chat，计算实现 Owner 4.7 Codex，数据 Owner 4.1，公共只读入口 Owner 4.0，生产串行集成 PM7。以 PO 批准 PRD v1.0 为依据。此文只登记实施合同。

## 消费与兼容

- Backend 调用 `query_performance(session, portfolio_id, request, *, at=None)`。调用方使用原受保护 Reader 绑定 Portfolio，传入已经 BEGIN、SQLite query_only 的 mode=ro Session。4.1 的 `period_inputs.read_period_inputs` 和 `latest_business_date` 在该读视点内运行；C 包不另建数据库、写源或刷新。依赖尚未安装时返回 `PERFORMANCE_INPUTS_UNAVAILABLE`。隔离/独立复算使用 `calculate_period_performance` 和已验证的固定输入。
- `PeriodInputsV1` 消费 4.1 的 `wealthpilot.period-inputs.v1`：Portfolio、范围版本、两端 B-1 payload 及 revision/hash、六来源及账户级覆盖、期间事实和证据引用。边界组件金额为带符号的净值。其他已含在主组件的融资/应收应付需要明确链接。省略资产行不能单独证明为零。
- A 的期间来源 `identity_coverage`、边界身份及账户净值资格、账户本金与归因覆盖分别消费。可选 `boundary_qualifications` 以业务日期、revision 和原始 evidence SHA-256 绑定，校验来源与账户归属，金额须附证据引用。已证净值可包含估算或覆盖账户净额，分项归因继续依据原组件和事件。保留 #100 原 PARTIAL 和 Hash。无资格补充时沿原严格规则，未知本金与未知净值继续阻断受影响指标。
- 本金和转移采用相对于账户的正入/负出。真实执行采用毛现金腿（买负、卖正）。费用为正成本、负返还，采用源证明的券商币种与 CNY 转换；通过明确的已含引用避免费税重复。跨界在途只有具备估值及原净值归属证据时才能计入。缺失资料保留原因，不推断零或短时插值。
- 请求使用 `PerformanceRequest`，`period={preset:{kind,selection}}` 或 `period={dates:{start_date,end_date_inclusive}}`，支持 `dimension, account_ref, instrument_ref, limit, cursor`。账户及证券筛选校验绑定 Portfolio 的期间事实，未知引用使用 `PERFORMANCE_ACCOUNT_NOT_FOUND` / `PERFORMANCE_INSTRUMENT_NOT_FOUND`。工具筛选不修改全组合范围。新 DTO 不改变 P5/B2 行为。
- `PerformanceResult` 的 Decimal 输出使用 `model_dump(mode="json")` 保留字符串，率用比例数，`Metric.display` 由 Backend 输出百分数两位，金额两位 CNY 采用 ROUND_HALF_UP。每指标有 status 和 reasons。六来源永远呈现；有证子集仍用实际子集资金边界计算，并以 PARTIAL 单列。分页版本绑定已选择的 Portfolio、请求/实际期间、维度/筛选和输入版本，变化返回 `PERFORMANCE_RESULT_CHANGED`。
- 首期按自然日计算 G 和唯一的 Modified Dietz。截尾仅用于进行中的预设周期，历史和自定义保留请求日期。类别和标的给金额；价格已实现/未实现采用可核对长仓的期间期初市值锚点，并要求交易和数量顺序资格，真实历史成本仍由 B2 保存。无法合理分配的差额单列。当前时点与已批准 #100 的捕获时点由日状态证据提供。

## 券商原生参考

`get_investment_performance` 默认维持原结果。显式请求 `include_broker_reference=true` 后，Reader 可读取私有配置中的 `broker_reference_path`。该路径指向已有本地授权配置的私有目录文件，内容包括 `version=1`、`portfolio_id` 和 `references`。每个老虎条目由数据 Owner 核准 `source=TIGER`、`account_ref`、`currency=USD`，并固定 `analytics` 的绝对私有路径与 SHA-256。`ledger` 和 `funding` 为可选的一对私有路径和 SHA-256；Reader 只在绑定组合的实际老虎账户内返回引用。

原生结果保留纽约真实报告日期及 USD 原生指标。卖出记账、费用、换汇双腿和次日出金仅在原件能唯一做精确算术核对时展示。此结果没有签发成交时点、跨户转账或日界净值。未配置或证据不匹配时不返回参考；正式指标、覆盖及分页摘要不参与这些补充证据的计算。

## 验证边界

[隔离金样](../tests/test_period_performance.py)涵盖资金流时点、估算、融资、跨账户/跨币种/跨期转移、清仓、类别、费税、异常及版本。以真实 4.1 输入读取器和固定临时 SQLite 做联调，与生产数据资格、实际部署和 ChatGPT 发现分开记录。正式只读发布需满足依赖资格和 PM7 串行发布。新生产流水未经过业务核对时，完整组合仍保持 PARTIAL/UNKNOWN。

## 休市日证券估值

4.1 可在同一只读复算中向 `read_period_inputs(..., security_closes=...)` 提供经原件核实的 `SecurityClose`。绑定组合、来源账户、标准证券、实际上市地、币种、市场交易日、未复权收盘价、来源及原件 SHA256。日期级证据的 `price_at` 保持空值。只认该交易所当地非交易日之前最近一次已完成的正式收盘，按真实日历检查半日市。排除全天候市场和正常交易日。

仅对有据数量、原币及适用日界 FX 齐备且缺价的证券生成 `close_projections`。投影在原 payload 外，纳入期间证据摘要。原日界版本、整户四小时校验、现金、融资、结算、本金及归因完整性门槛不变。估算值按 ESTIMATED 传播。默认空输入不读取原件，不改变公开工具或游标；该内部参数不向 MCP 调用方开放。

### V1.1 可选条件估算

日常 Chat 询问赚亏、收益率时，使用原工具并显式传 `include_broker_reference=true`。省略或 false 保持原响应。正式收益、`conditional_estimates`、`broker_reference` 独立。旧严格客户端如开启参考需接受新增可选字段。以各行的 scope、sources、currency、period（右端不含）、实际估值日期及 assumptions 为准。部分期间不能外推。不得混加不同期间、币种或已包含的账户及小计。

- 受控私有目录沿用 broker_reference_path 的父目录。每个来源最多一份 owner-only 的 investment-estimate-{source小写}-v1.json。首次发布由 Owner 根据已审核证据调用 estimate_archive.publish，绑定 Portfolio、来源、账户及原生身份摘要。仅保留估值、签名现金流、日期、假设与原件摘要，收益由读取时的原计算器计算。文件内容哈希防意外损坏，不能替代原件及归属核验。
- BJT_REVIEWED 使用明确同范围的人民币观察资料。仅四个不同的适用账户且同期间、同可比组才汇总，按日初权重重新计算，保留未证配对及在途假设。账户筛选不会返回其他账户或小计。已签收的历史期间不能随新报告漂移。
- NEW_YORK_DAILY 使用券商报告日的美元净值和本金，按日期代理北京时间日权重。可在周末沿用最近收盘，缺工作日截断，缺期初不输出。仅在原定时同步成功且已登记时更新。IBKR 复用已提交的 Flex，Tiger 使用原只读客户端读取 SEC 月初前一天至最近完整纽约日。重叠日去重，冲突或失败保留原件。MCP 查询只读。
- 正式输入、边界、分页和摘要不变。可选参考不属于正式分页快照，独立核对 evidence_sha256。缺失、损坏或账户不匹配时省略相应估算，不补零。无数据库迁移。回退时移走相应独立参考文件即可停用其更新与消费。

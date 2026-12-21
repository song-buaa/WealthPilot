# R1 投资收益报告 V2 输入与 Chat 任务

`report_input.read_inputs(session, portfolio_id, config_folder, cutoff)` 在调用者的已绑定 SQLite 只读事务中返回 `wealthpilot.investment-report-input.v2`。它不写草稿、正式归档或历史。`cutoff` 是北京时间已结束的日期边界。周日返回七天，周一至周六返回昨日；月、年累计按末个计入日决定，周报另有30和365日。`observed_at` 是实际读时钟，不能填作证券收盘时间。原有MCP查询合同继续适用。统一 Reader 可调用 `read_report_inputs(database, portfolio_id, cutoff, database_contract=...)`；在原 Portfolio 绑定及只读 Authorizer 中执行，返回同一输入结构。`valuation_observations` 保留边界的原观察、价格和汇率时钟。

## 应用任务指令

每天北京时间00:30执行一次。按当前北京时间日期确定排他截止日，周日使用周报替代日报。通过统一报告入口读取对应 R1 投资收益输入；没有该入口或没有可信证据时明确缺失。若仅现有工具可用，调用 `get_investment_performance`（`include_broker_reference=true`、精确含末日自定义区间），分别读取主期间、月初、年初，周日另读最近30、365天，续读全部标的。不得刷新账户。读取现存同周期自动收益周报仅作为候选证据，保留原指纹和版本。不得把其直接当作用户确认归档。

用原始 `metrics` 中的正式收益、资产变化、条件估算和券商参考分别展示；按实际期间、原币及依据标注，UNKNOWN 不补零。账户、类别、标的及资金活动使用返回证据；毛价格贡献不得当净收益；内部资金调拨及费用不得重复计入。日报简洁，周报含趋势、主要贡献、策略评价和质量说明。历史不足及超出覆盖的期间明确列出。保留统计截止、实际观察、原价时钟和报告生成时间。数据与图表数值来自同一输入，正式报告提交统一预览，等待用户确认完整版本后方可归档。保存 `input_digest`、`evidence`、模板版本和确认指纹，生成时间不覆盖源观察时点。先保留旧自动归档门禁，整体切换后旧系统候选生成仅作证据。

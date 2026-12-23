# 离线 AV × LEAN 研究模块

只研究；完整能力、来源与限制见[正式合同](../docs/v4.3/AV_LEAN_RESEARCH_INFRA.md)。这是已验收个人实现的最小迁入，不导入原Redstone，不提供HTTP取数/Key加载、生产服务、账户或交易入口。

`SOURCE`为个人受控的已合格AV冻结包（原B3导入格式：HASH_MANIFEST、raw/normalized/events/calendar/coverage及原生日历元数据）；`FROZEN`、两个`RUN`与`REPORT`必须是不同的、仓外个人非同步输出路径。不得把Key、原始行情或大体积工件放到Git仓库。缺原始事件/日历/hash时拒绝，不拿当前S3 DAILY/SPLITS子集冒充完整公司行动包。

```sh
python -m research_backtest.prepare "$SOURCE" "$FROZEN"
python -m research_backtest.verify "$FROZEN" /absolute/new-independent-output
python -m research_backtest.run "$FROZEN" "$RUN_A" --name buy_hold
python -m research_backtest.run "$FROZEN" "$RUN_A" --name annual_small_rebalance
python -m research_backtest.run "$FROZEN" "$RUN_B" --name buy_hold
python -m research_backtest.run "$FROZEN" "$RUN_B" --name annual_small_rebalance
python -m research_backtest.report "$FROZEN" "$RUN_A" "$REPORT" --repeat-runs "$RUN_B"
```

Docker运行只使用原锁定ARM64镜像和本机Unix socket、禁网、只读输入、专用输出，不自动pull/升级、不接受自定义配置模板。原生算法仅在容器内加载QuantConnect包，宿主纯模块不依赖该包或生产backend。

`--strict-settlement`必须在Docker前拒绝；不得catch拒绝后自动改默认模式重试。默认模式仍有原生分红舍入/除息日提前入现，不是严格现金可用模型。report须有锁定引擎完成记录、输入/观察hash和两个独立run_id才能给研究设施PASS；严格结算始终PARTIAL。复制一次运行或指向同目录不能算重跑。

数据采集Owner继续归WP原AV服务；本模块通过不可变文件交接，未来采集扩展沿原Owner，不另建客户端。既有个人冻结数据可直接导入并离线复现，代码不依赖公司GitLab在线或任何公司运行产物。

## S8 BTCUSDT 隔离执行验证候选（2026-12-23）

`spot_execution.py` 是非生产研究夹具，复用原限价和整 lot 算法及 OrderStatus 回报投影。输入须为已经冻结的策略目标、合格的模拟账户分配/余额/挂单、最小单位、报价、风险预算与模拟授权。仅接受 `SIM:` 账户及模块内具体内存 Mock，试验 journal 只使用临时 SQLite；无真实凭据、交易接口、生产状态、MCP、调度或策略选型。原股票整数订单和 Binance GET-only 客户端不变。真实执行需由相应 Owner 评审小数数量公共模型、独立已授权适配、费用币种、账户归属及真实风险审核/恢复后另行批准。

```sh
PYTHON_DOTENV_DISABLED=1 BROKER_MODE=mock python -m pytest tests/test_s8_spot_execution.py
```

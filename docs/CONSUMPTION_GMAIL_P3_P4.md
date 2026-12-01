# 消费自动同步 P3 与 Backend/MCP P4 交接

2026-11-28，MacBook 私有隔离验收。P4 Web 方案已取消。

建行补寄 PDF 的后续隔离接入和待审记录见 [建行双格式专项验收](CONSUMPTION_CCB_DUAL_FORMAT_ACCEPTANCE.md)。本报告保留 P3/P4 当时的验收快照。

## 接口与权限

| MCP 工具 | 合同 | 权限 |
| --- | --- | --- |
| `start_consumption_sync` | `request_id`（同一请求始终复用）、`confirmed=true`；立即返回 `run_id`，后台继续执行 | 显式同步写入，仅隔离业务库 |
| `get_consumption_status` | 可选 `run_id` 查询状态。省略返回授权、最近同步、数据更新时间、账单日期、覆盖、待审文件、未匹配退款分币种及账户筛选 ID | 只读 |
| `get_consumption_statistics` | 默认最近 12 个实际数据月；支持最新月、指定月份、指定月区间和精确日期区间。返回已知净额、两种月均口径、可比环比、一级/二级结构、趋势和覆盖限制 | 只读 |
| `list_consumption_details` | 日期、账户、金额上下限、分类状态与分类筛选，净额降序和分页。独立 `view=candidates` 查询 Eligibility 复核，分类待确认使用 `classification_status=NEEDS_REVIEW` | 只读 |

使用现有 MCP Server 的 opt-in 注册和现有 token/no-redirect/loopback 桥接。读工具通过 SQLite `mode=ro` 与 `query_only`，默认同步只允许专用私有目录下的独立业务库。正式库需要独立配置并通过现役共享库身份验证。账单内容只通过既有模型查询，工具对备注和交易摘要中的长号码和邮箱做遮挡，API 不返回原始 MIME、卡号或 OAuth 串。运行状态只暴露安全错误码。不会注册消费分类写入工具。

## 调度、幂等与归档

沿现有后端生命周期 APScheduler，`cron_enabled` 开启时使用 Asia/Shanghai 每日 09:00，含周末；隔离测试断言周六与周日触发时刻。Cron 和 MCP 启动同一服务。Gmail 官方 API 列表继续分页，已成功归档的邮件通过 Message ID 私有哈希收据跳过后续正文下载；未归档成功的邮件会重试。网络失败最多三次；授权失效给出重授权状态；建行发现和归档与招行独立，建行保持只审核。

后端使用进程间文件锁和持久运行记录屏蔽重叠触发，旧请求 ID 返回旧结果。进程中断可查询，并在下一次启动时收口为中断；已入库的原件由 P2 原子收据与原文件哈希保护。不同哈希的同期同事实跳过，首次就有冲突的账期整体暂缓。启动前检查手动比对原件 SHA 已归属既有 ImportBatch。无新增入库时 `notify=false`，运行结果仍保留供查询。当前未接外部通知投递。

异步调用沿用现有 MCP 先提交、再用相同 ID 查询的合同。持久运行记录归消费同步，避免占用投资研究 Worker 或牵连原全局超时。

## 真实数据验收

以 SQLite Backup API 对现有业务库做一致性只读备份，恢复到同权限隔离文件，完整性检查通过。12 份手动招商原件 SHA 均可对应既有 ImportBatch。使用实际 MCP 2.3 streamable-http 客户端调用四个工具，通过私有回环获得真实业务库数据并触发官方 Gmail 同步。

| 核验项 | 结果 |
| --- | --- |
| 首次完成的同步 | 3 份新账单、9 份同期同事实重复、0 待审、485 条新增流水。新增消费事件净额 〔金额见私有回执〕，计入对旧消费的退款后，全量已知净消费增加 〔金额见私有回执〕 |
| 重跑 | 新增 0、归档累计重复 12、待审 0，正文新增发现 0，净额变化 〔金额见私有回执〕，`notify=false` |
| 原始退款匹配 | 新匹配 19 笔，其中 1 笔跨账单。退款仍回写原消费归属月 |
| 查询用例 | 最近同步/更新时间、上月结构、滚动 12 月总额及月均、前 20 大额、旅行、待分类、待确认候选均通过协议调用；本次窗口内候选为 0 |
| 原子回滚 | 在另一个真实备份恢复副本中运行同样的 3 份真实账单并注入提交前异常，ImportBatch、Raw、Event、Projection、Interpretation 和入库收据均未提交 |
| 用户历史保护 | 对照原副本，67 条备注、8 条人工补录、6 条用户规则、740 条显式分类与 484 条分类审计逐行一致 |
| 建行 BYN 修复 | 两条原件按准确账单哈希和行身份对照，在副本原事件 ID 上追加正确的结算投影，净额增加 〔金额见私有回执〕；第二次更新 0，既有历史分类与备注一致 |
| 建行直发 | 官方 Gmail 本次发现 0；真实转发件仍单独保存，不投入 P2。〔金额见私有回执〕 差异、直发余额及同期去重等待补寄 |
| 硬性边界 | 前端差量 0，生产源库 SHA-256 未变，凭据和账单不进 Git，不启用正式 Cron |

本地仓库默认后端套件 3,925 通过、11 跳过。消费专项 290 项和 ChatGPT Skills MCP 协议回归 75 项全部通过，Offline M5 18/18。后端 CI 已增加完整消费测试入口，远端四项质量门待统一集成触发。

## 正式部署与回滚边界

后端 opt-in 读取 `WEALTHPILOT_CONSUMPTION_SYNC_CONFIG`（0600 JSON，键为 `archive`、`oauth_state`、`isolated_db`、`manual_cmb`、`cron_enabled`）。受保护路由独立使用 `WEALTHPILOT_CONSUMPTION_MCP_TOKEN_FILE`，现有 MCP 配置 `WEALTHPILOT_CONSUMPTION_MCP_BRIDGE_FILE`（0600 JSON，`base_url` 仅 127.0.0.1、`token_file`）。配置内容由操作者验证，默认不注册 MCP 工具和日程。配置的隔离副本不能是服务正式库或其链接。

正式部署以实际消费数据所在的现役共享库为权威。停写并完成一致性备份和隔离恢复后，使用 `scripts/migrate_b0_safety.py` 的 `--stage consumption` 执行 plan / apply / verify，只创建原 Gmail 入库收据表并更新共享 SQLite 合同。不得在业务运行中创建该表。

在同一私有配置中以 `production_db` 取代 `isolated_db`。它必须是运行 Backend 的 `WEALTHPILOT_DB_PATH`，并通过现有 `WEALTHPILOT_SQLITE_CONTRACT` 的路径、UID、权限、文件身份、Schema、WAL 和组合校验。正式写入默认关闭。确认手动招商账单哈希已在目标库提交，审核真实招行新增、去重和冲突后，显式设置 `production_sync_enabled=true`，保留 `cron_enabled=false`，先运行一次正式同步及幂等复核。同步事务只写消费导入表，SQLite 拒绝其他表写入及 DDL。建行自动入库默认关闭。准备启用时先用 `consumption` 离线迁移补齐审核和质量收据表，并保留共享库 v2 文件身份。按[双格式质量门](CONSUMPTION_CCB_DUAL_FORMAT_ACCEPTANCE.md)核验直发原件与真实 ImportBatch。确认的历史修复先在正式备份副本对照原件和行身份，再按独立变更回执处理。

通过生产和 ChatGPT 端验收后才启用每日 09:00 调度。回退先关闭 Cron 和主动写入，等待在途 Run 收口，保留归档和运行记录；有后续人工录入等并发写入时，采用定向修复，避免覆盖正式库。

建行主力卡仍按银行账期和真实交易月读取，支持出账日 5 日、还款日 25 日及调整产生的跨月长账期。保留招商信用卡、借记卡手动导入与历史分类。外币和银行账户不构成旅行分类规则。

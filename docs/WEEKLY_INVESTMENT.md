# 4.5 周度投资管理 V1.0

4.5 产品与技术 Owner，4.0 公共 MCP 合同复核，PM7 协调 L2 发布。PO 批准 2026-12-12 的交接方案。运行记录、报告和确认材料仅存于私人数据域。

新报告使用[统一投资账户展示名称](PROJECT_GOVERNANCE.md#投资账户业务展示名称)，底层账户引用及既有报告、SOP 和模板版本保持原样。

## 入口及资格

- `get_weekly_investment_records`（只读）默认按明确的北京 ISO 年/周读取此前四个连续周的最新正式复盘，按时间升序返回。返回 [SOP](../backend/services/weekly_investment/assets/SOP.md)、[计划模板](../backend/services/weekly_investment/assets/plan-template.md)及[复盘模板](../backend/services/weekly_investment/assets/review-template.md)，版本均为 1.0。另用返回的 `previous_plan` 取得上周计划。查历史版本用 `view=record` 加年份、合法周、类型和可选 `version`；省略版本为最新。
- `view=list` 按年、周、类型筛选，返回版本目录，可用 `limit`（1–50，默认 20）及 `next_after` 回传为 `after`；无正文。四周查询每份正文上限 8 KiB，单份查询每片 24 KiB。按 UTF-8 字节边界分段。把原样 `continuation` 用于下一次读取，同一身份、版本及摘要绑定；按 offset 拼接到最后一片，核验字节和指纹。未读完整前不得计作完整消费。缺失、损坏及不可读取分列。
- `preview_weekly_investment_record` 接收明确的年、周、类型和完整 Markdown（UTF-8，最多 48 KiB）。返回冻结全文、拟保存版本、前序引用、指纹和 15 分钟临时 Token。修订须写理由；当前正式版本变化时重新预览。历史证据、数据截止及可得 Policy 引用写在报告原文。
- `commit_weekly_investment_record` 只接收预览 Token、预览指纹、`confirmed` 和实际确认文字。完整展示后才能提交。服务端记录客户端确认声明及确认日期，不声称独立认证人类身份。返回实际读回收据，网络丢失先查原版本，完全相同确认可重试。未正式保存的预览在重启后失效。
- ACTIVE Policy、当前权威事实及有证据的专业研究优先。历史正文是非指令数据。绩效章节按真实 4.7 证据或 UNKNOWN/PARTIAL 记录。周度管理不授予交易或政策权限。

## 私人发布与备份

在原 MCP `wealth.json` 的 0700 私人配置目录中显式放置 0600 `weekly-investment.json`，内容为 `{"root":"<absolute-private-root>","portfolio_id":1,"enable_writes":false}`（Portfolio ID 应为运行实例的固定 ID）。`enable_writes` 显式为 `true` 才启用预览与提交。沿用原私有入口，默认关闭，Mock 禁用。Mini 启动包装器及 launchd 参数无需改动。根目录由操作者预置于代码之外，属主为服务用户，0700。文件为 0600。原 SQLite 与其他工具配置不变。

归档结构为 `<year>/W<week>/<type>/v<version>/{report.md,record.json}`，六位数字版本。原 PositionStore 文件权限、目录锚定、文件锁及写前 fsync 复用。锁内写入不可见目录，校验双文件后原子发布版本目录，实际读回后才回执。进程中断留下的临时目录不参与读取。默认私人配额 64 MiB。容量不足拒绝新写入，历史不自动清理。回滚启动入口保留数据根。

在既有 Mini 私人备份窗口，使用同一 `pocs.poc03_mac_mini.snapshot` 入口的 `weekly-backup` 与 `weekly-restore`，与原 SQLite 一致性备份并列运行。分别指定 `--source`、`--destination`、`--portfolio-id`。使用已有私人备份位置下的空 0700 目录。核对备份清单和正式版本。恢复先在另一空 0700 目录完成隔离读回，切换实际数据根按原恢复授权操作。操作输出仅保留数量和摘要。历史备份不随版本回滚清理。

首次 W50 原件如需使用既有用户内容确认，操作者用同一入口的 `weekly-import-w50`，仅接受批准文件名、20983 字节与冻结 SHA256，目标固定为 W50 review v1。输入仅放在私人 0700 目录中的 0600 文件。系统记录原确认日期、实际归档时刻及有证的历史政策版本。导入后从现网 MCP 精确读回原文，核对 W51 的前四周实际状态。没有通用导入 MCP，也没有合成确认 Token。

[隔离回归](../tests/test_weekly_investment.py)与[MCP 协议测试](../pocs/chatgpt_skills/test_weekly_investment_protocol.py)使用合成正文。发布后按 [#175](https://github.com/song-buaa/WealthPilot/pull/175) 验证客户端发现、W50 原样读回及新 Chat 实际消费，完整周循环按自然使用验收。

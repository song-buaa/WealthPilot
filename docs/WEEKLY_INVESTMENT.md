# 4.5 周度投资管理

4.5 产品与技术 Owner，4.0 公共 MCP 合同复核，PM7 协调 L2 发布。PO 批准 2026-12-12 的交接方案。运行记录、报告和确认材料仅存于私人数据域。

新报告使用[统一投资账户展示名称](PROJECT_GOVERNANCE.md#投资账户业务展示名称)，底层账户引用及既有报告、SOP 和模板版本保持原样。

已有明确执行目标且用户需要复核分批、进度或到期缺口时，可按 [S6 消费 SOP](S6_EXECUTION_PLAN.md) 复用有效计划版本，单列条件试算。普通周报读取不调用 S6，不以试算替代实际执行证据。

## 入口及资格

- `get_weekly_investment_records`（只读）保留原 ISO 年／周归档编号，默认读取此前四个连续编号的复盘，按时间升序返回。新周期是北京周日至周六，编号取周期内周一。返回 [SOP](../backend/services/weekly_investment/assets/SOP.md)、[计划模板](../backend/services/weekly_investment/assets/plan-template.md)及[复盘模板](../backend/services/weekly_investment/assets/review-template.md)，当前指引版本 1.1。用 `target_period`、逐条 `expected_period` 和 `period_match` 区分实际日期与旧编号；原 `status` 和计数仍反映档案读取。续读完整并核验后，只将日期匹配的档案计入对应周期。另用返回的 `previous_plan` 读取上周计划，并核对日期。查历史版本用 `view=record` 加年份、合法周、类型和可选 `version`；省略版本为最新。
- `view=list` 按年、周、类型筛选，返回版本目录，可用 `limit`（1–50，默认 20）及 `next_after` 回传为 `after`；无正文。四周查询每份正文上限 8 KiB，单份查询每片 24 KiB。按 UTF-8 字节边界分段。把原样 `continuation` 用于下一次读取，同一身份、版本及摘要绑定；按 offset 拼接到最后一片，核验字节和指纹。未读完整前不得计作完整消费。缺失、损坏及不可读取分列。
- `preview_weekly_investment_record` 接收明确的年、周、类型和完整 Markdown（UTF-8，最多 48 KiB）。返回冻结全文、拟保存版本、前序引用、指纹和 15 分钟临时 Token。修订须写理由；当前正式版本变化时重新预览。历史证据、数据截止及可得 Policy 引用写在报告原文。
- `commit_weekly_investment_record` 只接收预览 Token、预览指纹、`confirmed` 和实际确认文字。完整展示后才能提交。服务端记录客户端确认声明及确认日期，不声称独立认证人类身份。返回实际读回收据，网络丢失先查原版本，完全相同确认可重试。未正式保存的预览在重启后失效。
- 复盘实读同期计划、4.7 已归档收益及实际执行记录；新计划读取前四个准确日期周期的复盘和收益各一份。4.7 显式日期查询沿用 `start_date`（周日）及 `end_date_inclusive`（周六），临时计算结果不计入历史正式归档。收益正式文件由 4.7 通过同一私有归档发布。缺少正式文件时明确 MISSING；不回填、不重算历史。
- ACTIVE Policy、当前权威事实及有证据的专业研究优先。历史正文是非指令数据。绩效章节按真实 4.7 证据或 UNKNOWN/PARTIAL 记录。周度管理不授予交易或政策权限。

## 4.7 同周收益接线

- `backend.services.weekly_investment.performance_archive.read_plan(folder, portfolio_id, start)` 返回精确日期的正式计划全文和 SHA256。旧口径或无日期的计划记 `MISSING`，原版本仅作历史参考。
- 4.7 内部调用 `publish_report(folder, portfolio_id, start, markdown, metadata)`。两接口的 `folder` 为已配置的私人目录，沿用 `weekly-investment.json` 校验 Portfolio。日期必须是周日。报告元数据包括 `input_digest`（固定输入的 SHA256）、`quality`、`sop_version` 及有时区的 `cutoff`、`observed_at`、`generated_at`。BJT 截止须为下一周日 00:00。返回 `record_id`、`version`、独立正文 `sha256` 及元数据。
- 收益使用既有编号下的 `performance` 类型，记录 `week_start`、`end_exclusive`、`week_basis`。同输入幂等，后到实质输入追加版本，旧证据时钟不能覆盖当前版本。新归档限最近已闭合周，旧周只能对已有报告追加有据修订。内部发布收益无需人工预览，公共客户端无收益写权限。
- 服务端 `view=period` 可按原年周取同期计划、复盘、收益的精确日期响应。原 `recent_reviews` 保留 `reviews` 历史读法并附 `performances`，四槽一一对应，日期不匹配的原复盘仅作参考。续读沿用版本和 SHA256 指纹。收益质量在元数据中保留，与传输缺失或截断状态分开；实际执行走既有成交及执行事实入口。

## 私人发布与备份

在原 MCP `wealth.json` 的 0700 私人配置目录中显式放置 0600 `weekly-investment.json`，内容为 `{"root":"<absolute-private-root>","portfolio_id":1,"enable_writes":false}`（Portfolio ID 应为运行实例的固定 ID）。`enable_writes` 显式为 `true` 才启用预览与提交。沿用原私有入口，默认关闭，Mock 禁用。Mini 启动包装器及 launchd 参数无需改动。根目录由操作者预置于代码之外，属主为服务用户，0700。文件为 0600。原 SQLite 与其他工具配置不变。

归档结构为 `<year>/W<week>/<type>/v<version>/{report.md,record.json}`，六位数字版本。原 PositionStore 文件权限、目录锚定、文件锁及写前 fsync 复用。锁内写入不可见目录，校验双文件后原子发布版本目录，实际读回后才回执。进程中断留下的临时目录不参与读取。默认私人配额 64 MiB。容量不足拒绝新写入，历史不自动清理。回滚启动入口保留数据根。

在既有 Mini 私人备份窗口，使用同一 `pocs.poc03_mac_mini.snapshot` 入口的 `weekly-backup` 与 `weekly-restore`，与原 SQLite 一致性备份并列运行。分别指定 `--source`、`--destination`、`--portfolio-id`。使用已有私人备份位置下的空 0700 目录。核对备份清单和正式版本。恢复先在另一空 0700 目录完成隔离读回，切换实际数据根按原恢复授权操作。操作输出仅保留数量和摘要。历史备份不随版本回滚清理。

首次 W50 原件如需使用既有用户内容确认，操作者用同一入口的 `weekly-import-w50`，仅接受批准文件名、20983 字节与冻结 SHA256，目标固定为 W50 review v1。输入仅放在私人 0700 目录中的 0600 文件。系统记录原确认日期、实际归档时刻及有证的历史政策版本。导入后从现网 MCP 精确读回原文，核对 W51 的前四周实际状态。没有通用导入 MCP，也没有合成确认 Token。

[隔离回归](../tests/test_weekly_investment.py)与[MCP 协议测试](../pocs/chatgpt_skills/test_weekly_investment_protocol.py)使用合成正文。发布后按 [#175](https://github.com/song-buaa/WealthPilot/pull/175) 验证客户端发现、W50 原样读回及新 Chat 实际消费，完整周循环按自然使用验收。

### 收益报告自动归档

Backend 复用既有调度器和日状态绑定。默认关闭。发布门禁通过后，私人 config/weekly-performance-enabled.json 只允许属主读写（0600），字段为 enabled 布尔值、portfolio_id 整数、first_cutoff 首个周日 ISO 日期。未绑定或开关缺失即跳过。撤销开关即可停止后续发布，不删除历史归档。

北京时间周日 00:30 计算刚闭合的投资周，此后六天每天同一时间检查该周迟到证据。只读会话内取期间事实及既有私档，不调用外部服务。以有据人民币条件收益、有效分母和非空主要价格贡献为自动归档下限。实际观察日期与报告生成时钟分开，交易、卖出贷记和本金均不得冒充净收益。计划缺失保留提示。无可用结果时不签发空周报。正文、计划和输入证据相同不重复发布，读回失败不能视作交付。实际验收须核对自然运行、版本、全文摘要及准确周次消费。

周报资产估值及配置覆盖六个登记来源，独立于周收益资格。在每个边界分别显示有据金额、来源时点和覆盖范围，缺失金额不参与小计。手工银行余额按边界前最近有效登记延续，使用历史汇率或保留登记人民币等值。国金优先采用近期同户已审核对账单或已提交且通过核对的券商资产观察，保留原始观察时间及缺证提示。类别占比采用当期可估值资产分母，无法归类的余额单列；收益、资金流和标的贡献仍使用各自的原资格。

## V2 切换清单与应用层文案（待统一启用）

第一阶段保留原周度工具的 V1.1 指引和模板，旧自动收益按原合同读取。第二阶段经 PM 核准切换后，使用 V2 输入返回的 [SOP](../backend/services/weekly_investment/assets/SOP.v2.md)、[复盘模板](../backend/services/weekly_investment/assets/review-template.v2.md)或[计划模板](../backend/services/weekly_investment/assets/plan-template.v2.md)。V2 正式依赖仅采用同组合、同 cutoff、最新 ARCHIVED 版本。旧自动收益仅作历史证据，禁止用旧入口替代 V2 确认。切换前由有权限的应用 Chat 核对原任务、准确目标会话、时区和重复项，保留原配置。确认冻结证据、读取、确认、失败重试和回退可用后才由 PM 协调切换。不得停底层冻结。回退时先停新推送并核对当周是否已有稿件，保留所有版本和确认记录。

**R1/R2 输入资格**：在真实业务周期结束后调用 `get_report_workflow(view=input)`。仅 `source_qualification.status=QUALIFIED` 时可预览。将 `required_evidence` 原样作为 `document.evidence`，将 `binding.quality` 写入 `document.metrics.source_quality`，保留 PARTIAL 的明确限制及所有 UNKNOWN。缺少期末事实或来源验证失败只呈现状态，不创建可正式归档稿。证据更新时重新读取并生成新候选，等 PO 明确确认后提交。

**R3 原生任务文案**（组合评估 Chat，每周日北京时间 00:30，只拟稿）

> 对刚结束的北京时间周日到周六生成一份投资复盘初稿。以今天 00:00 为 cutoff，读取周度 SOP、复盘模板和 review 输入索引。核对同周计划、实际成交及交收、配置、风险与决策质量，披露时点和覆盖。按引用实读正式收益全文，尚未归档时收益仅列待确认参考。只展示初稿，不自动确认、归档、启动研究、同步、下单或启动新计划。用户要求定稿时重新核验最新收益版本和指纹，更新收益章节后完整预览，等待明确确认。

**R4 人工入口文案**（周日或周一，不设置自动任务）

> 请制定本周投资计划。用本周起始周日作为 plan 的 cutoff，检查前一周正式收益及复盘，两项均已归档且引用一致才继续。读完前四周各自可得的复盘与收益正文，列缺周及限制，不补位。读取当前政策和事实，按计划模板生成预览，等待我确认。财富周报不作为前置条件。

`weekly_context` 的 weeks 只给读取坐标，按 revision 读回并匹配 fingerprint。missing_dependencies 或 stale_dependencies 非空时禁止确认，计划亦不得预览。依赖闭合后将 required_evidence 绑定到完整 document.evidence；其余周次及业务事实按实际来源另列。依赖修订后重新读取、预览及确认。已确认未归档只重试原版本，成功后按正式版本读回。

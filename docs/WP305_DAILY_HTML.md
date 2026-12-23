# V2.0 日报固定 HTML 工件

关联 [#305](https://github.com/song-buaa/WealthPilot/issues/305)，WP-305-DAILY-HTML Round 01 / Round 02。只涉及投资收益日报及财富总览日报。沿现有 V2 读取、预览、确认、归档；周报、复盘、计划和已确认历史均无变化。候选模板的产品视觉资格及 ChatGPT 实际文件呈现必须独立验证。

## 使用路径

1. 原业务日频率下，`get_report_workflow(kind, cutoff, view="html_input")` 读取合格日界；旧 `view="input"` 及其它 view 不变。财富 HTML 输入增加同一冻结观察的原明细及趋势/结构，不用现时余额补造；投资增加截止前可信持仓快照名称投影，原权威收益、归因、成交、现金事实不改，名字缺失不猜。Sunday 拒绝 HTML。
2. 合格时调用原 `preview_report_workflow`：模板 `wealth-daily-html.v2` 或 `investment-daily-html.v2`（v1 已有工件仍可原字节读取），完整原 `required_metrics` 和 `required_evidence`，保留原 expected_parent 检查。渲染器只从保存候选确定性生成，内部将完整 HTML 原字节 Base64、文件名、类型、模板版本、大小与 SHA-256 写入同一不可变 draft JSON，进入报告指纹。外部普通 report 响应仅返回工件元数据，防止嵌入字节重复输出。无新数据库、公开 URL、模型调用或另一个存储生命周期。
3. `get_report_workflow_html(kind, cutoff, revision, view="draft")` 显式读指定待审版本；默认 formal 仅已确认档。返回文件元数据和 MCP EmbeddedResource（`text/html`、实际原字节 Base64），调用方需交付实际附件并验证下载字节/指纹。不支持 attachment 的客户端明确报告不可用，不把链接或元数据说成附件。
4. PO 实际阅读完整 HTML 后，在新消息确认同一 revision/fingerprint。沿原 `commit_report_workflow` 即时来源复核、确认回执与正式归档；后续读取正式报告和 HTML，SHA 与审阅字节一致。重试及过期来源行为保持，正式读取不重新渲染。旧报告缺 HTML 明确返回 HTML_NOT_AVAILABLE，不补造或改写历史。

## 门禁与回退

模板版本必须随呈现变化单独演进，已存 HTML 只读原字节。结构化数据不为视觉取整、补零或扩张收益资格。按序完成两份原件和手机对版、真实客户端取得附件、明确确认后正式工件读回，再依次原位修改既有任务的日报分支。每条任务的周报、触发时刻、目标 Chat 和用户确认门禁保持。回退只恢复原任务 prompt；原 HTML 工件和历史报告保留，旧版读者可读取同一报告 JSON，无数据库/schema 迁移。

## Round 02 展示合同

固定基准为私有交付仓 1eced0e10b7592dd50128946ff12cc732b854d8e 的两份 PO 定稿。v2 按 8/7 章明确结构消费用于显示的白名单字段；不拼接 Markdown、原因码或原始表格。收益归因仅消费各账户 aligned_attribution.instruments[].covered_contribution 和组合 aligned_attribution.categories、covered_contribution、account_unallocated、account_to_portfolio_translation_difference、portfolio_unallocated_after_translation、portfolio_unexplained_difference。缺失时留待核，禁止回退其他归因。财富资产分类采用原冻结结构化核心分类，银行分量及质量从原冻结提取；空值和历史间断保留。既有 v1 工件和正式归档仍读取原字节，切换自动投递须两份产品独立验收。

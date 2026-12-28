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

## 后端独立生成与只读投递（2026-12-24）

- 在原 Backend 调度器注册 `daily_report_workflow_html`，北京时间周一至周六 00:13/17/21/25/28 对当日已合格冻结输入准备两份固定 V2 HTML 待审稿。周日不运行，原 B-1、周报和人工确认归档入口保持。`report-workflow.json` 中 `auto_daily_html_first_cutoff` 显式启用，缺省关闭；仍受 Portfolio、activation_cutoff 和 enable_writes 约束。
- 投资日报沿同一日界与五个时隙读权威输入，冻结成功只保证有观察。00:13/17/21 仍缺账户、成交覆盖或组合资格时等候；00:25/28 按最新可用资格生成，缺口保留部分或未知。未取得合格闭窗输入时保持未就绪。周日原周窗截止，V2 仍从报告输入读当时证据，旧周候选不提升为正式。财富日报独立。
- 00:28 在本期尝试后，最多回读上一自然日报截止一次（周一回看周六）。仅带原定时标记的投资首稿且仍待审，可在同日末槽或次日报窗口合计追加一次。日、周迄今、月迄今资格集合须严格增加，已覆盖事实不得丢失。父指纹、来源、写门及锁内状态重核。价格、时间、金额或文字变化本身不触发。原件只增不改，人工稿、旧稿、已确认、已归档及修订版受保护，无新增采集、推送或确认。未决再晚到资料沿原人工预览流程。
- 币安条件口径仅覆盖已绑定现货及同户 BTC、USDT 活期。原同步按有凭证、同户、未限流条件复用只读采集；币种及分页完整性、时钟、行情、FX、原币勾稽失败则降级。活期申赎按内部划转，奖励含在底层份额变化中。条件桥不补冻结、全钱包本金或合约归属。历史凭证重建、余额观察与价格时刻、钱包尾段及本金流向假设随原输入摘要交付。

- 两份报告独立失败隔离。复用原 Source Qualification、ReportWorkflow.preview、固定模板和不可变版本。伴随 Markdown 从同一固定显示结构生成；结构化数据、证据与 HTML 同一指纹。相同内容反复运行复用已保存版本；发现现存不同输入/人工版本时报告冲突。下述带自然来源凭据的投资日报仅能追加独立预览，确认仍须人工。
- 可选 `private_html_download` 包含现有 Tailscale Serve HTTPS base 与批准的唯一 owner login，保存在原私有配置，不进入 Git。原 `get_report_workflow_html` 仍返回实际嵌入 HTML 及摘要，可附带 `private_download_url`，使用现有 Web loopback proxy、Tailnet 身份及后端严格指纹绑定只读提供相同原件；无配置、缺失/不匹配身份拒绝，禁止公网或 Funnel。正式和待审版本保持原状态，HTTP 不重渲染。
- 只有后端独立生成及真实原字节读取验收通过后，原 00:30 日报分支才切为只读获取；周报及用户人工确认后归档合同不变。自动任务完成与附件或经验证私有链接实际送达分别验收。

### 自然稿的来源和补正判定（#335）

- 原时隙和归档合同不变。提前就绪需六个不同登记来源均有界值、同户条件金额及可用 Modified Dietz，原成交和组合门独立保留。银行金额近似单列。到达有界等待上限仍可出具带缺口的待审稿，计算资格不随落稿放宽。现有晚证补正比较主窗、周、月的业务资格集合，在保留端点及已有估算资格的前提下才允许严格改善；原系统签名首稿最多追加一次。原版、人工变更、归档和前置指纹校验保留。
- 周日仍读北京自然周，复用同一期间投影。原周证据版本、周待审稿、正式档、产品消费各自核对；日报调度不得代替周报。周稿没有可信生成来源时，只能核对现存时间、证据指纹和读取资格。私域原件读取与应用推送到达分别留证。

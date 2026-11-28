# WealthPilot 消费账单 Gmail Collector P1

## 2026-11-28 MacBook 验收

| 项目 | 结果 | 证据 |
| --- | --- | --- |
| PERSONAL_MODE_AUTHORIZATION | PASS | 用户在控制台创建 Personal mode 项目，并在系统浏览器确认 Desktop 授权。已核验新旧客户端和 Refresh Token 均不同，仅授权 Gmail readonly |
| GMAIL_READONLY_ACCESS | PASS | 新项目经 Gmail 官方 API 查询并读取招商邮件头和原始 MIME |
| TOKEN_REFRESH | PASS | 独立进程使用新客户端的本地离线凭证立即刷新并实际读取 |
| LONG_TERM_AUTH_READINESS | PASS（配置级） | 用户确认项目为 Personal mode，Google 文档确认该模式免除 External / Testing 的 7 天过期规则。客户端 JSON 本身不提供 Audience 字段 |
| LONG_TERM_AUTH_7D_REAL_VERIFICATION | 非阻塞 | 即时刷新已实测。依据产品决策，跨 7 天专项不作为研发或发布门槛，后续由正常运行持续观测 |
| CMB_REAL_PDF_ACQUISITION | PASS | 12 个 Gmail 原始 PDF，2025-12 至 2026-11 每月一份 |
| CMB_ADAPTER_COMPATIBILITY | PASS | 当前 CMB PDF Adapter 解析 12/12，月份取银行账单事实 |
| CCB_REAL_EML_ACQUISITION | PENDING | 去除列表部分字段掩码后，官方 API 对已验证发件人和账单主题返回 HTTP 200、0 封匹配邮件。暂无原始 MIME |
| CCB_ADAPTER_COMPATIBILITY | PENDING | 手动真实 EML 已完成下列核对，Gmail 下载链以及币种和总额差异仍待验收 |
| SOURCE_DEDUPLICATION | PASS | 真实招商 PDF 对照 12 个手动原件，9 份不同 SHA-256 但同一期且交易事实一致，3 份未找到同期手动原件。重复归档重跑识别 12 个相同 SHA-256，新增 0 |
| FULL_REGRESSION | PASS | 消费测试套件 281 项全部通过，含 Gmail 空结果、Adapter Golden Harness 和滚动窗口回归 |
| PRODUCTION_DB_MUTATION | 0 | Collector 仅使用 Adapter 准备和独立文件归档 |
| SECRET_LEAKAGE | 0 | 客户端配置和 Token 未出现在输出或 Git；采集日志仅输出汇总和安全错误类别 |

P1 证据含账单月份、统计数量及状态，真实报文和凭据仅留在本机私有目录。招商借记卡继续通过原手动导入入口。

后续建行转发样本、Adapter 修复及招商隔离自动入库的最新证据见 [P2 验收报告](CONSUMPTION_GMAIL_INGEST_P2.md)。

原 Analytics 回归的首个请求关闭了测试会话并回滚了未提交的账户夹具，导致后续请求退回系统日期。修复后在请求前提交夹具，并固定测试时钟为 2026-11-28。默认窗口先锚定 2026-08，新增 9 月消费后滚动至 2026-09。生产 Analytics 保持原实现。

### 建行手动 EML 交叉核对

- 12 份真实手动原件全部可解析。独立 8 列 DOM 明细计数与 Adapter 均为 585 行。Adapter 的表格提取产生 12 组重复表签名，去重后保留真实行重数。
- 逐行原币和结算金额、正负号均一致。Adapter 输出 575 行 CNY、10 行外币，69 行为负。1 行明确退款类描述且为负。2025-10 的 2 行源交易币种为非 ISO 表示，源结算币种为 CNY，Adapter 保留金额但丢失明确结算币种，币种验收未通过这 2 行。
- 原件 36 个币种级摘要的「上期余额 + 本期消费及费用 − 本期还款及退款 = 本期余额」均成立。用解析明细按结算币种回推本期余额，33/36 对上。剩余 3 项保留核查，离线证据未能证明所有摘要项目均出现在可见交易明细中。
- 建行 Gmail 原件与手动原件去重仍待取得真实 Gmail EML 后验证。

### 后续信用卡数据源要求

建行信用卡将逐步承接境内与境外日常消费，成为主要信用卡数据源。招行作为备用卡，采集能力与历史数据一并保留。建行账单日由每月 12 日改为 5 日，新的还款日为 25 日，下次出账和还款分别为 2027-01-05 和 2027-01-25。后续实现以银行提供的起止日期为准，覆盖账单日调整时的跨月长账期。

本次只读检查 MacBook 现有数据库，4 个建行信用卡账户均无已存的 AccountPurposePreference。未来使用实际运行库确认是否存在旅行弱先验。若有，按生效日期调整为综合用途并保留历史分类。

## 手动运行

在 WealthPilot 检出中使用安装了项目依赖的 Python。选用已核验非同步、位于 Git 之外的私有状态目录。CLI 创建的私有目录和文件模式分别为 0700 和 0600。下面的变量在操作者本地指向实际路径。

```sh
python -m backend.scripts.collect_gmail_statements --state-dir "$WP_GMAIL_STATE" \
  authorize --client-json "$WP_GMAIL_CLIENT_JSON"
python -m backend.scripts.collect_gmail_statements --state-dir "$WP_GMAIL_STATE" \
  collect --bank cmb
python -m backend.scripts.collect_gmail_statements --state-dir "$WP_GMAIL_STATE" \
  collect --bank ccb
```

首次授权在系统浏览器选择接收账单的账号。CLI 不打印 OAuth URL 或回调参数。完成后，私有 `oauth.json` 保存 OAuth 客户端绑定和离线凭据。每次采集先主动刷新，长时间运行由 Google 客户端处理过期的访问令牌。若授权失效，在同一运行主机上重新执行 `authorize`。原始附件从 Gmail 原始 MIME 解包，建行直接保留原始 EML。

首次采集前可通过 `--manual-cmb` 或 `--manual-ccb` 提供对应银行的手动原件路径。现有 ImportBatch 在后续入库时使用 SHA-256 识别同一文件。P1 另外用 Adapter 提取的账户标识和账单日（或周期结束日）识别同期，再比较带重数的规范化交易行。同一字节内容只归档一次；不同字节的确认重复进入 `duplicates/`，含不同交易事实的同期版本和资料不足的原件进入 `review/`，新原件进入 `originals/`。手动原件比较对新归档生效，已有归档按原路径保留。后续流程应审核 `review/`，且只将 `originals/` 作为导入候选。

## 长期授权和 Mac mini

Personal mode 目前使用独立私有状态目录，旧 External 项目及其 0600 本地授权备份继续保留。验收采集统一指向新目录。Personal mode 按 Google 文档不受 7 天 Testing 限制，但仍受用户撤销、账号或组织策略等授权条件约束。跨 7 天复验应直接执行 `collect`，避免重新授权后把新令牌误当作原令牌的长期验证。

Mac mini 后续授权时，通过既有 Tailscale + 个人原生 SSH SOP，经加密连接只传 Desktop Client JSON 到 Mini 上的私有目录。先以 `umask 077` 创建目录及文件，使用 0700 / 0600，按批准的发布流程供应同版本 CLI。优先在 Mini 本地图形会话执行 `authorize`，由用户完成授权，使 Refresh Token 直接生成在运行主机。无需复制 MacBook 的 Token。P1 验收在 MacBook 完成。

Google 官方依据：[OAuth 刷新令牌有效期](https://developers.google.com/identity/protocols/oauth2)、[Audience 设置与 Personal mode](https://support.google.com/cloud/answer/15544987?hl=en)、[验证例外](https://support.google.com/cloud/answer/13464323?hl=en)、[Gmail Scope](https://developers.google.com/workspace/gmail/api/auth/scopes)。

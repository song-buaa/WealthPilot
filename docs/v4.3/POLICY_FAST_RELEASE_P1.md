# Policy Configuration & Fast Release P1

[#127](https://github.com/song-buaa/WealthPilot/issues/127) 开发候选。适用于现有支持类别、现有 ETF 和合格美国上市普通股战略目标。原三张不可变表、原 scope、原 SQLite 写事务及原读取引用保留。版本 `wp.policy.config.v1` 与 Bundle 序号分别管理。

## 配置与来源

`status --config-out <私有目标文件>` 从当前 ACTIVE 导出可编辑目标。目标使用十进制字符串，例如 `"0.04"`。资产类别集合保持原约束，已合格美国股票 ETF 可增删或替换，直接股按稳定发行人 ID 输入一次。未指定额度与实际未用额度分别处理。一级节点从已支持类别计算。利益相关风险阈值、原策略分母、临时现金上限和美国核心权益底线均从批准前序继承。BTC 目标和中性现金因原条款另有批准资格，留在强化审批路径。若新权重无法维持原弹性上限、联合约束或核心权益底线，本期拒绝发布。

编译产物冻结完整配置、原始来源 SHA、继承约束、八条风险规则、身份记录及目标到证券的绑定。既有受控证券映射与 Owner 核准的补充上市身份数据共同使用。补充数据经 Owner 查验证券类别、官方来源、有效期及证据 SHA 后放入受保护安装清单。目标文件不能提交自己的身份数据。身份冲突和过期在 preview 与发布前检查。已冻结快照回放使用当时绑定。

美国股票 ETF 资格由原证券身份 Owner 复核，新增身份放入同一受保护安装清单的 `etf_listings`。记录须绑定产品名、发行方、canonical symbol、市场、USD、ETF 类别、CUSIP/ISIN、来源 SHA、SEC 身份对照及有效期。有效记录随候选冻结，发布前重新与清单核对。目标内权重必须为正且合计 100%。配置资格与 4.1 成分数据资格分开。退出战略目标的产品仍可持有或作为比较基准，原绩效基准和研究方法不随目标改名。历史配置继续按原冻结格式重算。

配置生成新的可读 Markdown 和结构化快照。原理念保留原字节，混合配置章节重算目标数字，原则与风险条款沿原批准模板。发行人身份无法确认时拒绝发布该目标。政策读回不提升实际持仓分母资格。

## 命令

```sh
python -m backend.services.investment_policy.config_cli \
  --db "$WP_POLICY_DB" --shared-contract "$WP_POLICY_SHARED_CONTRACT" \
  --environment PRODUCTION --scope portfolio:1 \
  status --config-out "$WP_PRIVATE_DIR/targets.json"
```

后续命令使用相同前缀。

1. `preview --config targets.json --out candidate.json`。在 0700 私人目录内生成 0600 候选、派生 Markdown 和两份来源 SHA。读取人核对完整 Diff、候选 SHA、预期 Bundle 和前序。preview 只读政策库。
2. 人工签名工具生成独立批准 JSON，其中 contract 为 `wp.policy.fast-release.v1`，包含 `operation=PUBLISH_L1`、`candidate_sha256`、`environment`、`scope`、`store_identity`、`approved_by`、实际带时区的 `approved_at` 和独立 `approval_id`。批准人使用独立保管的 Ed25519 私钥对该 JSON 的规范化 UTF-8 字节（递归排序键、紧凑分隔、保留 Unicode、无终止换行）生成原始 64 字节签名，例如 OpenSSL 3 的 `pkeyutl -sign -rawin`。批准 JSON 和签名沿原操作员安全通道交付。
3. `publish --candidate candidate.json --approval approval.json --signature approval.sig`。校验签名、当前安装、候选和前序，执行六路候选兼容确认及原 Backup API 保护。一个事务追加 DRAFT、VALIDATED、APPROVED 和 RELEASE。保留 stdout JSON 作为发布回执。
4. 激活后六路只读执行实际读回。若发生 `ACTIVATED_READBACK_PENDING`，用同一候选、同一批准和签名重试，或用 `status` 重新核验。旧前序已被其他发布取代时显示历史已记录及当前已改变。事务中断保留旧 ACTIVE。正常路径无需重启。
5. 回滚用 `preview --rollback-to <已正式发布Bundle ID> --out rollback.json`，独立签署 `operation=ROLLBACK`，再用 `rollback` 执行。回退到只识旧格式的代码前，先在兼容版本追加经批准的历史 Markdown Bundle 回滚事件并验证六路读回，继续保留配置化发布历史。

## 首次安装

沿原 Mini 发布机制安装获批的 main SHA。现有三表及历史可由新代码读取，无政策 DDL。生产固定读取 `/private/etc/wealthpilot/policy-fast-release.json` 的 root 所有且不可被操作用户改写配置。根清单预置实际批准人、公钥、代码和 store 身份、scope、独立备份目录、受控身份数据及六个候选/ACTIVE 探针命令。签名私钥不进入此清单、代码或部署主机。首次上线需验证该清单和探针后再开放运行。

探针通过 stdin 收到 phase 及 scope。CANDIDATE 另含冻结 Bundle，探针绑定已安装代码并检查对应消费者兼容。ACTIVE 通过各自的实际只读入口取回当前引用，返回 consumer、phase、code_sha、runtime_id 和 policy_reference。ACTIVE 探针不接收目标 Bundle。可用本仓 `python -m backend.services.investment_policy.config_probe --consumer <名称>` 绑定六个原入口，读取现有 Mini `installed.json`。Web 和 MCP 的 ACTIVE 探针需由安装者指定现役 127.0.0.1 端点，Web 如需鉴权可指定 0600 headers 文件。内嵌候选探针不启用完整后端、不启动持续服务。生产安装清单和运行实例的实际接线属于首次安装验收。激活前后收据各自检查，任一路径失败不产生最终 PASS。

隔离运行使用 `--environment ISOLATED_REHEARSAL --rehearsal-trust <私有清单路径>`。不使用生产密钥、进程或政策库。现有 MCP 仍仅提供政策读取。本期没有远程政策写入入口。

## v1.1 单次批准与正文修订

| 操作 | P1 | v1.1 |
| --- | --- | --- |
| 权重 | 配置预览、独立签名、原子发布 | 沿用 P1，可用同一个可信操作入口 |
| 正文 | 源内批准标记、分开预检和发布 | 一次冻结双来源及结构化差量，批准凭据单独绑定 |
| 上线 | 分阶段保留审计 | 预检及备份后，在一个事务内追加 Stage、Validate、Approve 和 Release，再读回六路 |

可信操作员使用原 `config_cli` 入口及私有 0700 工作目录。以下命令均继承既有数据库、scope、环境参数。

1. `export-content --out /private/path/editor` 导出编辑底稿。此时剥离历史源内批准标记，旧版不写入。
2. 编辑理念及政策的 `## 11. 非执行政策说明`，或在不改变规则运算符、范围、动作的前提下修改 §6.1 已支持的发行人阈值及对应引用。BTC 子合同、B3 和其他结构化条款沿用旧版。需要改变现有未支持的结构化语义或增加计算能力时，使用原 Policy Owner 发布路径或先完成代码研发。自由文本按描述性内容处理。
3. `preview --philosophy /private/path/editor.philosophy.md --policy /private/path/editor.policy.md --out /private/path/candidate.json` 冻结文件及候选。L1 仍使用 `preview --config ...`。向 PO 呈现原文、语义差量、两份来源 SHA、结构化 SHA、候选 SHA 和前驱。
4. PO 仅在对话中明确批准完整候选 SHA 及发布。可信操作员随后运行 `publish --candidate /private/path/candidate.json --confirmed-ref <正式批准评论链接>`。可以沿用原 `--approval ... --signature ...`。批准后原文及候选不再改动。
5. 一个回执包含 PolicyReference、来源 SHA、序号、批准引用和六路读回。若已提交但读回待完成，使用同一候选及同一审批记录续办。并发前驱变化、新的候选或过期需重新预览及批准。回滚仍有独立批准。

`--confirmed-ref` 调用既有受保护信任文件中配置的 `approval_command`。签名操作员须核验真实 PO 授权，签名对象包含候选 SHA、动作、scope、环境和数据库身份。命令接收标准输入 JSON，返回 `{"approval": {...}, "signature": "<Ed25519 hex>"}`。续办必须取得同一签名和批准时刻。评论 URL 本身不构成授权。部署前须核实现有可信签名操作员适配，本次开发不安装生产接线。MCP 仍只读。

隔离验收通过旧版确切 v4 金样重新派生，先以旧合同回放历史，再通过 v1.1 重发同一 BTC 内容并验证后续 L1 继承。新合同不会把任意新 BTC 治理正文自动识别为可执行规则。


### 正文中的人工资金管理指南

用同一 `export-content → preview → publish` 入口。当前登记流动资产分母下，L2 允许独立修改 §5.1 挂单与交收说明、§5.3 人工短期周转说明及 §7.2 第 3 项资金检查。范围由原文固定边界定位；边界缺失、范围外字节变化、结构化语法或涉及受保护政策主题的混改须走原审查路径。现金预算、BTC 条款、禁令、交易前检查其余项、投资理念与其它条款保持原字节。预览的 `changes.manual_guidance` 逐项记录完整前后文，由原确切候选批准和签名绑定。文字仍供人工审查，实际可用资金、风险评估和交易权限沿用原确定性业务合同。发布后正常 L1 渲染从该版本原文开始，后续同范围 L2 可直接预览及发布。

### 登记资产分母的 L3 内容候选

沿原 `preview-content` 验证冻结原文。仅允许与 v5 前序匹配的 §1.2、§5.1、§5.2 限定修订，结构化差量为 `registered_asset_scope`。该差量要求 `PUBLISH_L3` 的确切候选签名，在同一次受控发布中验证已安装代码、前序身份、原文哈希、完整候选、结构化哈希、实际备份以及六路读回。原 L1、L2 和回滚验证维持。覆盖统计不改变战略目标、阈值、稳健池现金预算、偿债和资金使用权限。新代码部署后仍执行 ACTIVE v5，只有确切 L3 候选获得授权并激活后才执行新分母。

### 独立空头方向准入（L3）

加密货币与黄金方向可由独立的确切候选批准纳入正式政策。原现货 Governance、目标及风险门限继续用于既有现货范围。新 short_direction 合同仅表达个案准入路径，工具、杠杆、预算、资金及执行均须独立确认；现货预算不能作为空头保证金。候选独立走 PUBLISH_L3，六消费者读回后才确认生效。

§7.1 与完整 §7.2 联合修订只接受已登记的前后两节原始字节指纹对（#408）；理念、前缀、尾部分隔及其余正文须逐字节相同。仍由 L2 `changes.manual_guidance` 分节记录前后文并复算，必须独立批准确切候选。该路径不增加交易权限；旧版 §7.2 第 3 项资金检查沿用原边界与回放。

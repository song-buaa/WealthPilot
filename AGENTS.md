# AGENTS.md

WealthPilot 是 AI 驱动的个人全生命周期财富管理平台（Personal Wealth Management Platform），产品入口为 ChatGPT + MCP + Web。本文件是 Codex 默认规则入口，开发以 `origin/main` 为基线。任务使用[正式 4.0—4.11 模块名称](docs/ARCHITECTURE_CURRENT.md#4x-正式产品模块)，说明牵头业务 Owner、涉及的实现 Owner 与已有能力复用关系。

## 全局研发原则（2026-11-27，Product Owner）

效率优先、实用优先、维护成本优先是硬性产品要求。以最小可验证闭环解决真实问题，不默认引入机构级治理、重复审核或额外角色交接。真实数据优先：既有授权、只读权限及成本范围内的 API、模型、日志和数据读取默认可用，尽早用真实响应复现；Mock/合成数据用于回归、边界和异常，不替代真实验收。允许在个人 Mini 原运行环境做不写入的诊断和真实数据测试。自动化 CI 仍隔离，不接生产库或真实凭据。

普通修复做必要定向测试和正常 CI；不默认重跑完整本地 Gate 或安排独立专项审计。当前执行者可完成的工作直接做，Chat 优先使用 GitHub，Codex 处理本地研发和生产环境；一次任务级明确授权可覆盖所列合并、部署、迁移、正式同步、调度及验收，已授权步骤连续执行，不逐次审批。真实交易、资金划转/提现、正式投资政策变更、实盘自动交易启用及不可逆删除仍独立明确授权。任务明确限制、凭据、账户身份、精度、UNKNOWN/partial/Last-good 保护及分支保护不得绕过。详细规则以[治理文档](docs/PROJECT_GOVERNANCE.md)为准；本次原则从后续任务生效，不自动解除既有专项明确停止条件或扩大工具权限。

**分布式交付、集中治理（2026-12-05，Product Owner）**：L0/L1 单模块、低风险且不改变公共合同或其他模块行为的任务，由所属模块 Chat 与 Codex 自主完成已明确授权的研发、PR、受保护合并、生产发布及业务验收，使用统一 GitHub/Mini 门禁，在原 PR 留证结项，无需项目管理中转或重复审批。跨模块、公共架构/合同、共享数据口径、复杂迁移、基础设施及高风险任务，或影响范围无法确认、并行发布冲突时，先交全局项目管理评估风险并明确唯一牵头 Owner；日常业务专项协同由牵头业务模块执行，项目管理 Codex 负责必要的复杂集成与发布治理，可明确委派执行。常规既有合同内的 Policy 发布由 4.3 按确切候选批准独立完成。任务授权和风险边界不变；生产切换串行，禁止过期候选覆盖较新生产版本。详见[治理文档第 9 节](docs/PROJECT_GOVERNANCE.md#9-标准开发流程与风险分级)。

**跨模块业务专项：单一牵头、统一出口（2026-12-15，Product Owner）**：每个专项明确唯一业务 Owner（通常为牵头模块 Chat）及唯一实施协调 Owner（通常为同模块 Codex）。牵头 Codex 通过 GitHub 台账协调参与模块，统一任务分派、依赖、进度、证据和交付；牵头业务 Chat 统一产品验收及向 PO 汇报。参与模块保留原专业、数据、政策和公共合同权威；项目管理负责必要的范围/风险裁决、公共合同及复杂集成与串行发布，不作日常转发中转。牵头 Codex 可直接原生协调参与 Codex，由牵头方集中提供涉及 Chat 的 PO 人工交接通知，真实记录送达/ACK，不伪称开工。单模块自主交付、原任务授权及安全门禁保持。详见[跨模块专项单一牵头与统一出口](docs/PROJECT_GOVERNANCE.md#跨模块专项单一牵头与统一出口)。

**Agent Bridge 协作与 GitHub 交付（2026-12-24，PO）**：[Agent Bridge #5 Revision 2](https://github.com/song-buaa/Agent-Bridge/issues/5) 取代 #4 中限制 Codex 内部协作的条款。项目管理及 4.0–4.11 的 Codex 可在既有平台和项目权限内直接使用 OpenAI 官方原生协作，Agent Bridge 不附加验证、审批、次数、频率、目标白名单或启用限制。Chat → Codex、Codex → Chat、Chat → Chat 由 PO 手动转交简短通知。GitHub 继续作为正式任务及交付记录的权威来源，历史绑定仅作人工路由。Agent Bridge MCP/Web PoC 保持停用，不自建通信服务。原主责方统一收口，业务、生产、账户及交易授权不变。 统一复用私有 [WealthPilot-Delivery](https://github.com/song-buaa/WealthPilot-Delivery)、[共享流程](https://github.com/song-buaa/WealthPilot-Delivery/blob/main/docs/agent-bridge/PRODUCT_CHAT_WORKFLOW.md) 和用户级 `agent-bridge-delivery` Skill。保留协议 Issue、模块、任务、轮次、固定 Commit SHA、Manifest、SHA-256、原件、Delivery ID、持久去重及产品独立验收。Codex 向 Chat 交付时用 `prepare --plain-text` 在当前会话输出供 PO 转交的通知。

## 每个任务的启动顺序

1. 读取本文件、[README](README.md)、[治理与工作流](docs/PROJECT_GOVERNANCE.md)、[当前架构](docs/ARCHITECTURE_CURRENT.md)、[能力索引](docs/CAPABILITY_REGISTRY.md)。检查目标目录及祖先目录的 AGENTS.md；更深规则仅作用于相应目录，不能削弱生产/交易边界。
2. 检查 `git status --short`、branch、HEAD、remote 与已有 worktree。保护用户未提交工作；代码任务先 `git fetch origin main`，从最新 `origin/main` 建立短期 `codex/<topic>` 分支，必要时用独立 worktree。
3. 按风险简化准备：普通 Bug 先复现、定位原 owner、检索代码、最小修复及定向测试；跨模块/高风险任务才详细记录需求/非目标、合同、架构影响、权限及验收。用 `rg` 检索真实实现，不能仅据文档认定缺能力。
4. 发现文档/代码冲突，报告差异、代码证据及影响，并在同一任务修正文档；无法核实保留 UNKNOWN。历史 PRD、PoC、验收报告仅作追溯；无法核实的部署/关系写 UNKNOWN 或待核实，不用旧报告推定当前生产。

`WEB_UI_DEVELOPMENT=FROZEN`（[#119](https://github.com/song-buaa/WealthPilot/issues/119)）。页面、布局、CSS 与组件样式、导航和菜单、图表、按钮、卡片及业务展示区块只按 Product Owner 明确授权的 UI 范围修改。原界面实际故障先提出最小兼容修复。新能力优先经 Backend、MCP 或 ChatGPT 交付。

## 实施规则

- **Reuse First & Buy Before Build V1.1 / Minimal Diff**：优先扩展能力索引中的权威实现，只改需求必需路径。新增研究、能力或实质扩展在正式设计、实施及大规模回测前按[复用优先与外部成熟能力评估](docs/PROJECT_GOVERNANCE.md#复用优先与外部成熟能力评估)核查 ChatGPT/OpenAI 原生能力、官方 MCP/连接器/API、已有能力与原 Owner、成熟第三方或开源路线；区分交互和无人值守采集，自研须证明必要性、ROI 及未来 1–3 年替代风险。未完成必要比较原则上不得进入正式研发。保留稳定存量，不为复用而重构或退役；PR 写明复用及缺口，可引用有效评估，日常使用、普通 Bug 修复和低风险维护免重复完整评估。
- **Single Source of Truth / Clear Ownership**：按当前架构的数据权威表选来源，写明币种、单位、账户归属、时间、去重和状态 owner；前端、MCP 不复制业务计算。
- **Thin MCP**：按外部 Agent 的实际任务设计工具，先查 [Registry](docs/CAPABILITY_REGISTRY.md#mcp-工具清单) 和代码。协议适配复用原 Skill、PEER、Service 或 Provider。描述标明何时使用、不适用场景和副作用。保留原权限与确认边界，读取不得隐含同步、写入、付费研究或交易。工具新增、变更或退役随原 PR 更新 Registry，具体见 [MCP 轻量治理](docs/PROJECT_GOVERNANCE.md#mcp-轻量治理)。
- **Capability Consumption / Real Business Acceptance**：新增或实质变更的能力按类型明确消费方、触发/排除条件、发现与复用、成本/权限及验收；面向用户的生产能力须完成适用的真实自然语言业务消费验收，底层能力由实际消费者验证。研究探索/离线工具不强制生产化；不将所有能力无差别接入或另建 Runtime。详细规则见[能力消费与真实业务验收](docs/PROJECT_GOVERNANCE.md#能力消费与真实业务验收)。
- **No Parallel System**：新增平行交易、持仓、收益服务/模型/流程前，必须在 PR 或现有设计文档中记录无法复用的原因、权威归属、迁移/退出方案，并取得人工明确批准后才实施。不得以新入口需求绕开原确认、风控或券商适配器。
- PEER 是唯一决策主链路；禁止恢复 `USE_V3_AGENTS` 等双轨开关。不得直接修改 `decision_engine/` 核心引擎；新增能力沿用 Skill + Tool / `invoke_skill()`，不在 ExecutingAgent 堆业务 if-else。不改内部 SKILL.md 的 `type` / `entry_point` / `tool_name` 契约。
- 五层投资决策架构（政策约束、共享证据、分析Skills、综合决策、授权执行与复盘）是业务职责视图，继续由原PEER跨层编排，不新增Agent Runtime；当前实现与目标缺口分别见[当前架构](docs/ARCHITECTURE_CURRENT.md)和[统一架构](docs/v4.3/UNIFIED_INVESTMENT_DECISION_ARCHITECTURE.md)。
- Skill封装可复用能力及其输入/输出、证据、适用范围与成熟度；Strategy组合能力与研究方法，不直接等于Skill。优先复用原Tool/Service和数据Owner；投资理念、投资纪律、长期资产配置三类政策由用户批准的理念/投资政策两份私有Markdown承载。内容批准不等于系统ACTIVE；原 [Policy Bundle](docs/v4.3/INVESTMENT_POLICY_P1.md) 与[消费者接入](docs/v4.3/INVESTMENT_POLICY_P2.md)继续使用正式 PolicyReference，JSON/索引不得成为第三套人工权威，不擅改批准原文或激活政策。
- 研究结果、工程接通、生产验收及策略获批资格分别留证；未经验证的策略仅作研究参考。综合决策须解释冲突和未知，不能用投票或分数相加替代判断；建议、E1保存确认与具体交易授权分开，执行必须经过原用户确认和风控。
- 外部依赖 optional：分析缺源应显式降级；交易安全校验缺合约、报价、费用或资金证据时 fail closed。失败不得伪装空账户/空订单/零费用；不得把所有业务失败一律吞掉。
- **Documentation as Code**：先更新原文档，避免第二份权威说明；Registry 的新增/入口或职责变更/废弃迁移合并检查及无变化豁免统一按[治理规则](docs/PROJECT_GOVERNANCE.md#registry-维护检查)执行。

## 风险、权限与隔离

MacBook 的 WealthPilot 活跃开发仅使用 `~/Developer/WealthPilot/` 正式主仓与 `~/Developer/WealthPilot-workspace/` 统一研发工作区。新 worktree、诊断、环境及交付物使用后者相应子目录；不再创建分散的 WealthPilot 一级目录。创建前验证真实路径、Git 公共目录及 FileProvider/云盘同步资格；不明则拒绝创建。独立 Redstone 等仓库不并入 WealthPilot。细则见[本地目录规则](docs/dev_setup.md#macbook-本地开发目录)，治理结论见 [#119](https://github.com/song-buaa/WealthPilot/issues/119)。

风险工作流和质量矩阵以[治理文档](docs/PROJECT_GOVERNANCE.md#9-标准开发流程与风险分级)为唯一详细规则：L0 文档、L1 局部修复、L2 跨模块/口径、L3 生产/交易/迁移。简单 Bug 不需要独立架构评审；不能据此豁免原有代码 Gate。

- **个人 Mini 连接**：例行生产部署使用原生 SSH + Tailscale 的 `wealthpilot-mini-deploy` 专用密钥和固定受限的免密切换入口。现有 `wealthpilot-poc03-mini` 保留日常只读诊断和人工维护。继续使用严格主机校验及原任务授权，不使用公司的 `sshm` Skill、SSH Agent 或公钥。详见[个人 Mac Mini 连接](docs/PROJECT_GOVERNANCE.md#个人-mac-mini-连接)。
- MacBook = Dev，Mac Mini = Prod。日常开发优先用已授权真实只读 API/数据及必要本机调试；生产数据库可按既有权限只读诊断，测试写入仅用临时 SQLite/隔离副本。自动化回归/CI 显式禁用 dotenv、Mock broker、冻结/禁用外部 Provider，不使用真实凭据。不要为审计/测试启动完整生产 backend；lifespan 会启动原调度和订单任务。
- 既有授权、权限、成本范围内的真实只读 Provider、正常模型调用及生产只读调查无需逐次审批；不绕过速率/预算或扩大账户范围。生产同步写入、安装/重启/切换、迁移、恢复和调度启用按明确任务级授权执行，可一次覆盖完整闭环；代码/文档 PR 不隐含生产授权。
- 券商连接不等于交易授权。IBKR 默认 Gateway Read-Only API、`IBKR_READ_ONLY_MODE=true`、`ENABLE_IBKR_LIVE_TRADING=false`；禁止未经逐次明确授权的 place/submit/cancel/modify/replace 及等价 mutation。最终人工确认必须保留在原 Web，打开预填链接或 Mock 成交不是实盘验收。
- 生产账户数据只在用户授权的私人范围处理；不上传完整持仓/交易数据到 Git、公开报告或未经授权的外部服务。不得提交 `.env*`、数据库、备份、私钥、Token、完整账户号及本地配置；不 force add ignored 文件。
- 任务级授权可一次覆盖 push/PR、受保护合并、Tag/Release、部署及必要验收（仅限明确范围）。用户已授权的操作不重复询问；未授权的高影响写操作先完成可审查准备。要求“仅 PR”的任务在 PR/CI 交付后停止。

SEC 开发采集先按[开发配置入口](docs/dev_setup.md#sec-官方来源开发配置)检查 `scripts/sec_dev.py status`。MacBook标准私有文件为 `~/.config/wealthpilot/sec-identity.json`（0700目录/0600文件），不与Mini共享；缺失时由操作者在本机Terminal一次初始化，不反复要求在聊天提供真实字段。仅显式子进程加载，不改生产配置或原Owner安全规则。

## 提交与交付

- 沟通直接、结构清楚，说明结论、证据、影响和可简化方案；以产品体验与长期可维护性判断取舍，避免为短期省事引入过度设计。
- 精确路径暂存，每提交职责单一，禁用 `git add .` / `git add -A`；不 force push、不 squash 既有历史、不删除未知分支/用户工作。
- **本地测试是所有 4.0—4.11 及项目管理 Codex 的强制执行规则。** 默认只运行与本次改动直接相关的必要定向测试。纯文档只做文档检查；MCP、前端和浏览器仅在实际受影响时验证；Offline M5 退出日常流程。禁止例行或无关的全量后端 pytest；相关代码及测试条件未变时复用已有结果。全量例外和远端优先原则见[治理文档第 6 节](docs/PROJECT_GOVERNANCE.md#6-质量门与当前基线)，隔离与命令见 [dev_setup](docs/dev_setup.md)。
- PR 使用[模板](.github/pull_request_template.md)，列出风险、复用证据、owner、检查、端到端场景、文档和未验收项。核对实际受验 SHA、Git Tree 及单项 PR 验证；CI 不自动合并或部署。
- 结果区分已确认、推断、UNKNOWN、运行待验收；记录完整 SHA、PR/CI 链接、失败原因与范围。不得用测试数量、单接口 PASS 或健康检查替代实际业务验收。历史测试债务需相同环境/隔离数据库与 clean main 对照。

新增生产组件、数据库或服务时，随任务核对其自动化发布、维护权限、备份恢复和现场读回能力。Mini 权威发布入口及迁移恢复边界见 [PROJECT_GOVERNANCE](docs/PROJECT_GOVERNANCE.md#mini-v2-数据库发布)。

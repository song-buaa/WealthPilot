# WealthPilot 项目治理基线

> 更新日期：2026-12-02。本文只维护长期工程流程、风险、质量与发布边界。开发基线为当前 `origin/main`；历史版本/生产快照不是实时状态或新的操作授权。

## 1. 当前产品与架构

产品入口见 [README](../README.md)，系统分层、模块职责和数据权威统一见 [ARCHITECTURE_CURRENT](ARCHITECTURE_CURRENT.md)，已有能力及复用入口见 [CAPABILITY_REGISTRY](CAPABILITY_REGISTRY.md)。产品当前处于稳定使用与需求驱动局部优化阶段。Chat、Codex、PR、Issue 使用[正式业务模块名称](ARCHITECTURE_CURRENT.md#4x-正式产品模块)，注明牵头业务 Owner；跨模块任务同时注明数据、政策或实现 Owner 与复用关系。历史记录保留原称谓。

## 全局研发原则（2026-11-27）

Product Owner 明确要求效率优先、实用优先、维护成本优先。适用于 4.0—4.9、全局项目管理及个人独立策略仓库；职责矩阵继续沿用 Issue #119，执行者优先直接完成可做事项，Chat 使用 GitHub 做台账、审查、集成和 CI，Codex 处理本地研发及生产环境，不增加重复角色交接。普通修复以真实复现、最小差量、必要定向测试、正常 CI 为闭环；不默认大型独立审计、全历史复验或额外基础设施。独立任务不因无关问题互相阻塞。

既有授权的真实只读 API、日志、数据读取、正常模型调用及开发测试默认允许，限当前任务、既有账户/凭据权限和合理成本/速率；新增付费产品、超预算、扩大凭据/账户范围或真实写入不在此默认授权。代码合并、生产发布、数据库迁移、正式数据同步、定时任务启用可由一次明确任务级授权覆盖完整闭环，包括必要预检、备份、执行、验收和已批准恢复方案，不按技术阶段重复审批。真实交易、资金划转/提现、正式投资政策变更、实盘自动交易启用、不可逆数据删除仍需明确独立授权；批准的确切政策候选可一次授权全发布链，不需要重复审批，但尚未实现的发布入口不得冒充可用。凭据/隐私、账户身份、金额精度、UNKNOWN/partial/Last-good、原风控和分支保护不削弱。明确的任务级限制优先；本规则从后续研发任务执行，不自动重开旧任务、解除专项停止条件或授权实际生产变更。

`WEB_UI_DEVELOPMENT=FROZEN`。覆盖页面、布局、CSS 与组件样式、导航和菜单、图表、按钮、卡片及新增展示区块。前端变化须有 Product Owner 对具体 UI 范围的明确授权。原界面出现实际故障时可提出仅恢复功能的最小兼容修复，验收原交互及权限。后端、MCP、数据、策略及消费能力优先经 Backend、MCP 或 ChatGPT 交付。使用现有 PR 检查记录 UI 授权和差量。统一 Web 设计由 Product Owner 另行发起；届时将现有「财富总览」页面更名为「综合财务管理」（4.9）。见 [#119](https://github.com/song-buaa/WealthPilot/issues/119)。

## 2. 运行模式

- **MacBook Dev**：数据源开发尽早在已有授权和只读权限内验证真实 API、账户、行情、成交和业务数据；故障优先取得真实输入、异常栈和运行证据，保留私有脱敏复现，不猜测修改。自动化回归/隔离测试使用临时 SQLite、`PYTHON_DOTENV_DISABLED=1`、Mock broker、冻结/禁用 Provider；不借用真实凭据或生产可写库。Mock 用于回归、边界、异常，不替代真实验证。命令见 [dev_setup](dev_setup.md)。
- **Public Demo**：固定 Seed / 隔离库、`PUBLIC_DEMO_MODE=true`、`BROKER_MODE=mock`、默认禁用外部行情；Provider gate 阻断真实 LLM/行情/券商/交易；Demo 密码缺失 fail closed。
- **Mac Mini Prod / Private Full Mode**：代码与用户本地 DB、配置、凭证、日志、备份分离；允许在原环境用已授权的真实 Provider、日志及只读数据库诊断和测试；严格只读连接/原只读入口，不触发同步、订单或其他副作用。同步写入、安装/启停/切换、迁移和恢复按明确任务级授权，可一次覆盖。生产不直接修改业务代码，修复回 Dev / PR。
- 非 Demo 完整 backend 的 lifespan 包含原调度/同步、孤儿扫描、订单轮询与触发评估；审计/测试不能为图方便启动它。CI 或文档发布均不暗含生产启停授权。

### 个人 Mac Mini 连接

WealthPilot 是个人项目；个人生产 Mini 只沿既有 **Tailscale + macOS 原生 SSH + 本人交互密码建立 ControlMaster** 连接。固定 alias `wealthpilot-poc03-mini`，目标 `songbin@100.97.137.119:22`，ControlPath `~/.ssh/wpmini-poc03/c.sock`，使用 `ControlPersist yes`，无空闲超时。每次先执行 `ssh -O check wealthpilot-poc03-mini`，有效时直接复用。连接主动关闭、设备重启或网络连接实际失效后，由本人在 MacBook Terminal 按 SOP 重新认证。首次建立命令继承别名配置，省略命令行的时长覆盖。现有 master 沿用启动时的设置，更新从下次建立时生效。Codex 不索取密码或尝试替代身份。

**禁止在 WealthPilot 使用公司的 `sshm` Skill、公司 SSH Agent 或公司公钥。** 严格主机校验及原 SOP 固定指纹继续生效；主机记录缺失不等于密码问题，不关闭校验、不接受新指纹、不擅改 SSH/生产配置。连接成功不扩大当前任务的生产权限。

唯一详细操作指南是现有本机 `MacBook-MacMini-SSH-SOP.md`，当前迁移位置：`/Users/songbin/Developer/_archives/2026-11-01/Documents/Codex/2026-10-30/task/MacBook-MacMini-SSH-SOP.md`。旧 Documents 路径只作追溯；文件再次迁移时按文件名在已验证 Developer 根下定位，不重建旧入口。本节只维护规范和指针，不复制连接指南或保存凭证。

## 3. 分支与提交策略

- `main` 是唯一长期集成分支。新任务 fetch 后从最新 `origin/main` 建短期 `codex/<topic>` 分支；继续已有 PR 时复用其分支并核对 base，不创建重复 PR。
- 保护其他分支/worktree 和未提交工作；未知历史分支、用户文件和 worktree 未确认用途/授权前不删除。不长期维护 develop/release/个人 handover 分支。
- 按可独立验证、可回退的最小职责分步提交，提交信息采用 Conventional Commits 风格（如 `docs:` / `fix:` / `feat:`）；精确路径暂存。禁止 `git add .` / `git add -A`、force push、squash 既有历史、force add ignored 本地配置。
- push/PR、合并、Tag/Release、部署可在一次任务级授权中明确范围及条件。已授权的下一步不重复询问；仅 PR 的任务停止在 PR/CI，明确授权合并的任务按第 6 节完成集成，未包含部署授权的任务不默认部署。

## 4. 版本、Tag 与发布

- SemVer：破坏兼容 major、兼容功能 minor、修复/治理可作 patch 或后续 main 提交。Tag 使用完整 `vX.Y.Z`，只在明确发布授权下绑定已验收的不可变提交，不移动/重建历史 Tag。
- 功能完成、代码合入、组件安装、激活、Tag 和具体业务验收分开记录；package/FastAPI 包版本不代表产品发布版本，main 或全局 current 不证明某个生产组件版本。
- 版本历史见 [CHANGELOG](../CHANGELOG.md)、[release 记录](releases)；2026-10-16 组件观察及旧测试基线保留在[审计报告历史记录](GOVERNANCE_AUDIT.md#5-原治理文档历史记录)。后续状态按时间/组件/完整 SHA 新增证据，不把旧表当实时事实。
- 发布候选须同步相关文档、检查敏感文件、通过适用 Gate；文档 PR 默认不部署。集成/部署步骤统一见第 6 节。

## 5. 安全边界

- `.env*`、本地配置、SQLite、备份、私钥、Token、完整账户号和真实财务 payload 不进 Git / 公开报告 / 未授权外部范围；公开验收仅留脱敏时间、状态和比较结论。
- 券商连接不等于交易授权。IBKR 默认 Gateway Read-Only API 开启、`IBKR_READ_ONLY_MODE=true`、`ENABLE_IBKR_LIVE_TRADING=false`；未经逐次明确授权，禁止 place/submit/cancel/modify/replace 及任何等价 mutation。
- 生产 MCP 读取工具按原只读边界运行。独立启用的同步、研究启动及私有写入沿各自权限和确认机制。最终人工交易确认仍在原 Web。打开链接、预览、Mock 成交和参数 `confirmed=true` 均不替代真实人工授权。历史私人读取/PoC 授权不自动扩展到当前任务或其他 workspace。
- 查询/连接/超时失败须显式报告，不伪装空账户、空订单或零费用；现有缺源降级例外及质量限制见架构，规范要求不冒充代码已全面满足。
- 共享 SQLite WAL 的 Web/原服务写入和 MCP 只读边界不得放宽。按现有契约核对路径/属主/文件身份/schema/Portfolio/WAL；合法业务更新不与固定迁移 SHA 比较。使用 SQLite Backup API 一致性备份，不直接复制活动库、不因旧 0400 副本说明覆盖权限/数据。实现/恢复证据见 [Batch 1](WealthPilot_4x_Web_Data_Sync_Batch1.md)。
- 凭证默认最小权限。既有个人宽权限例外仅按[原部署记录第 9 节](WealthPilot_4x_Phase1_PoC03_MacMini_Deployment.md#9-tunnel-v0016-修复后继续执行已有配置数据和-key-保留)的单成员/本人空间、普通独立 Key、明确接受及时间/Key 绑定适用，`minimal_permissions_verified=false` 不得改写，其余 Gate 不豁免；不授权共享访问/交易，也不消除历史凭证事故。未核实条件不扩大例外。

## 6. 质量门与当前基线

### 本地与端到端验证

- 普通局部修复：真实复现（适用时）、任务相关定向测试及现有四项 CI；不默认在本地重复执行 CI 已覆盖的全量 pytest、frontend lint/build、Offline M5。跨模块、关键计算、生产权限/迁移等按实际影响补必要契约、完整场景或本地回归。保留现有远端四项 Gate，不绕过失败；区分本地和 CI 证据。
- L0 仅文档：本地执行 `python scripts/check_engineering_docs.py`、`git diff --check`、语义/引用走查；不要求重复本地全部业务测试，但现有四项 CI 仍全跑。必要文档检查配置/脚本的 L0 变更也必须通过完整 CI。
- 自动化回归使用隔离环境、临时库及关闭/冻结 Provider，不以个人 .env/DB 或真实服务可用为前提。真实只读验证与自动化回归分别留证，数据源不把首次真实验证推迟到发布。怀疑回归按需同条件与 clean main 对照；历史测试数量不是当前基线，更不能代替实际业务验收。
- Offline M5 自带环境白名单、冻结 LLM/Search/Knowledge/Clock、固定 Seed、Mock 与公网 socket guard；默认报告到系统临时 artifact，仅显式 `--update-report` 更新 tracked 报告。
- Live M5 在已有明确覆盖该场景及合理模型成本的任务授权内使用 `--mode live` 与 `M5_ALLOW_LIVE_PROVIDER=1`，无需逐次审批；仍临时 Eval DB、禁止券商/订单 mutation，不进入 CI、不替代离线 Gate。
- 涉及关键业务时验收完整场景：输入/身份/来源 → 规则/数据/状态 → Web/MCP 呈现 → 人工确认边界 → 过期/失败/重试/一致性；Web/iOS 分别记录。测试数量、接口 PASS、健康检查或 synthetic=false 不代表生产业务验收。

### Automated CI

[Quality Gates](../.github/workflows/ci.yml) 保持四项：`Backend tests`（compileall、文档 checker、全量 pytest）、`Frontend checks`（lint/build）、`Offline M5`、`MCP PoC tests`（原隔离协议/共享库/部署 guards 与合成 E2E）。专项环境/命令以 workflow 为准；根 pytest 不覆盖全部专项目录，不能冒充全覆盖。

CI 对 main / codex 分支 push、面向 main 的 PR 及手动 dispatch 运行，contents:read、独立 timeout、同一分支或 PR 新提交取消旧 Run。不配置真实 Secret、不访问个人 DB/真实业务 Provider、不执行订单 mutation；不自动修复、提交、合并或部署。候选 exact HEAD 四项全绿才可集成；Linux CI 不替代 ARM/账号/设备实际验收。

### Main branch protection

2026-10-17 核对的 ruleset `Protect main with Quality Gates` 对 main 要求 linear history、禁止删除/force push、三个 required checks（Backend tests / Frontend checks / Offline M5）及 strict up-to-date；项目额外要求 MCP PoC tests 同样通过。平台未强制 PR/review 不构成绕过授权；项目仍须 PR、必要审查和明确合并授权（可包含在任务级授权中）；普通修复不默认额外独立审计。每次合并核对实际规则，不为方便关闭规则或使用 owner bypass。

### GitHub 集成与 Mac Mini 部署

1. 检查全部 worktree，fetch 最新 main / PR head，保护无关工作；按授权 push 候选和更新 PR，检查 exact HEAD 的全部四项 CI。失败或实质性问题未解决不能合并。
2. 核对已有明确合并授权（可为条件性任务级授权）、最新 base 与候选 ancestry 后，按 linear-history 允许方式集成；可 fast-forward 推送已验证的相同 HEAD 到 main（不 force / bypass、不 squash 既有历史）。base 变化则形成可审查新候选并重跑 Gate。
3. 核对 PR MERGED、remote main / origin/main / local main 与预期 SHA，检查 main CI，记录 PR/Run/完整 revision。更新 local main 只在对应 worktree 干净且可 fast-forward 时进行，不覆盖其他工作。合并不创建 Tag/Release、不代表生产验收。
4. **任务授权包含部署时**，先列生产影响、备份/预检/切换/验收/回滚与停止条件；Mini 沿用原 `install-github`，安装确认的 main ancestor 完整 SHA 和 exact-commit 四项 CI 成功。复用原组件环境、共享库、配置和凭证，不重复迁移、不复制 Dev .env。
5. 安装不等于激活；必要一致性数据备份和旧启动入口备份完成后，在已授权范围内连续切换原组件，验收健康/契约/原功能及必要设备场景；失败恢复入口并核对健康。组件 SHA、依赖/资产、时间分别记录；离线包仅应急。
6. 代码回滚前核对数据/schema兼容性，不盲目覆盖共享 WAL。数据库回滚不能撤销券商已接订单；撤单/重试等 mutation 另行授权。常驻恢复、代理网络、每个数据源和真实成交逐项留证，不从 CI/health 推导全部 PASS。

## 7. 当前已知限制与技术债

业务范围、数据质量及待验收项统一维护在[当前架构第 7 节](ARCHITECTURE_CURRENT.md#7-数据质量与验收边界)和能力索引，治理文档不维护第二份能力状态表。养老金金额级去重/刷新验收的原记录保留在[审计报告](GOVERNANCE_AUDIT.md#5-原治理文档历史记录)。这些记录不能扩大下一任务范围。

工程债务：未知历史分支确认所有者前不删除；前端大 bundle 拆分仍待独立任务，不在治理整理中顺带重构。

## 8. 文档权威与仓库卫生

| 文件 | 唯一维护职责 | 引用关系 |
|---|---|---|
| [AGENTS.md](../AGENTS.md) | Codex 默认行为硬规则、启动必读入口 | 引用其余三份核心文档和 README；不复制详细架构/工作流 |
| [ARCHITECTURE_CURRENT.md](ARCHITECTURE_CURRENT.md) | 当前分层/模块边界、数据与状态权威 | 引用 Registry 的代码/测试入口、治理的变更流程；不定义第二套发布规则 |
| [PROJECT_GOVERNANCE.md](PROJECT_GOVERNANCE.md) | 风险、标准开发/复用检查、测试、PR/CI、发布和生产安全 | 引用架构事实、Registry 索引、PR 模板及历史证据 |
| [CAPABILITY_REGISTRY.md](CAPABILITY_REGISTRY.md) | 已有能力、权威入口、复用方式、测试/限制索引及 MCP 工具清单 | 具体口径回链架构，维护条件由第 9 节定义；不创建业务权威或独立工作流 |

实际代码和相应运行/测试证据优先于过时实现文档；出现冲突必须报告证据及影响，并在同一任务修正文档；无法核实写 UNKNOWN，不自行编造。代码事实不豁免权限，安全冲突保留更严格边界。README 是产品/上手入口，CHANGELOG 是历史，PRD 是目标；均不自动证明当前实现/生产状态。

历史报告/PoC/归档保留当时事实，不作为长期阶段规则或当前授权；不删除仍有引用的历史材料。重复副本/导出物删除前核对引用，需保留者先在仓库外备份。收尾检查任务 worktree 干净且无敏感 tracked 文件，不要求清理其他用户工作区。

## 9. 标准开发流程与风险分级

开发前按风险做最小准备：L0/L1 明确问题、复现/检索、原 owner、最小改动和定向测试即可；L2/L3 按实际影响补需求/非目标、架构/合同、来源/账户/币种/单位/时间/去重、权限及验收。用 Registry 和代码检索已有服务、adapter、模型、API/MCP 和测试；索引没有列出不代表能力不存在。

| 等级 | 示例与默认工作流 | 验证/人工边界 |
|---|---|---|
| L0 文档/规范 | 原文档整合、检查配置，无业务行为改变 | 文档检查/走查与四项 CI；不启动业务/生产；按任务授权 PR 或集成 |
| L1 局部 Bug/UI | 复现、定位原 owner、最小修复，无需独立架构评审 | 必要定向测试 + 正常 CI；适用时 smoke/E2E，不因局部修复获得生产写权限 |
| L2 跨模块/口径/接口 | 列边界、状态/账户、兼容与最小扩展，复用原 owner | 代码 Gate + 合约/完整用户场景；新增平行体系先有架构依据/迁移退出及人工批准 |
| L3 交易/生产/权限/迁移 | L2 加权限、必要备份、预检/恢复及停止条件 | 原安全/幂等/partial/unknown/恢复验收；既有只读调用默认允许；同步写/启停/恢复可任务级一次授权；交易仍独立授权，未做标 runtime-pending |

风险取最敏感路径。开发中执行 AGENTS 的 Reuse First / Minimal Diff / Single Source of Truth / Thin MCP 等硬规则；架构影响按原专项设计或 PR 留可追溯决策，不引入新的大型治理框架。

### Registry 维护检查

每个 PR 必须给出能力变化判断，按以下触发条件处理：

- **新增业务能力**：检查 Registry 是否需新增条目或扩展已有条目；需要则同 PR 更新，不需要则说明已有覆盖及理由。
- **修改权威代码入口或职责边界**：必须同 PR 更新对应条目/链接，口径或 owner 关系改变同时更新架构。
- **废弃、迁移、合并能力**：必须同 PR 更新状态、替代入口、复用建议与限制，避免继续指向旧 owner。
- **无能力变化（如局部 Bug）**：PR 写“Registry 无需更新”及原因；不要求机械修改索引或无关架构文档。

### MCP 轻量治理

1. **先复用，再决定入口。** 在 [MCP 工具清单](CAPABILITY_REGISTRY.md#mcp-工具清单) 和注册、Worker、业务代码中查同类能力。新增要解决独立的外部 Agent 任务，写明原工具无法复用的具体缺口。参数差异优先由现有工具兼容扩展。协议层只做输入校验、权限限制、业务路由和安全投影，计算及状态归原 Skill、PEER、Service 或 Provider。
2. **让 Agent 能选对工具。** 新工具使用稳定的 `snake_case` 动词和业务对象组合，例如 `get_`、`list_`、`preview_`、`start_`、`save_`。描述交代何时用、何时转用已有工具、是否访问外部来源、耗用付费额度或改变持久状态。输入明确身份、范围和时点。输出保留单位、来源、数据时间、质量和运行状态。Schema、参数及错误码以代码为准。
3. **权限按实际效果核对。** 静态存量、带外部查询的只读结果、研究、预览与持久写入分别说明。MCP 注解用于提示，服务端的权限、账户及快照绑定、预算、幂等和人工确认继续独立执行。只读查询不得隐含同步、写入、付费研究或交易。缺证、过期、进行中、失败和未知维持原区别，错误只返回可操作的稳定安全码。已有请求或作业按原 ID 查询，未知或超时不自动重做。
4. **随业务 PR 一起维护。** 新增、改名、影响语义/权限/注册条件的修改及退役，更新 Registry 对应行，填原 PR 模板的复用证据与维护判断。兼容入口的合并或退役先核实调用者、替代路径和迁移限制。无 MCP 变化沿用原流程。
5. **复用现有验证。** 影响注册或权限时，在该工具原协议回归中验证条件开启和关闭、注解与实际行为、必要的拒绝/失败及兼容路径。文档 checker 负责链接。新行与代码注册、业务入口和已有测试同 PR 核对，不维护第二份 Schema，也不把任何生产工具总数写入治理门禁。沿用现有四项 CI 和风险分级。

涉及 MCP 工具对外合同变化的生产发布，按 [MCP 工具合同发布与 ChatGPT 验收](WealthPilot_4x_Phase1_PoC03_MacMini_Deployment.md#mcp-工具合同发布与-chatgpt-验收) 刷新并验证客户端工具，在原发布回执分别记录服务端、工具发现及真实调用结果。

### 提交与验收

出现失败先停止依赖该结果的后续步骤，报告证据与影响、定位原因，再做定点修复和重新验证；不盲试、不跳过失败继续发布。

1. 复核最小 diff/敏感性并精确暂存；执行第 6 节适用 Gate 与完整场景，CI-only 和本地证据分开。
2. 按上面的 Registry 条件同步文档；其他架构/接口/数据口径变化更新对应现行文档/契约，无变化写 N/A + 原因。
3. 填[PR 模板](../.github/pull_request_template.md)：问题/结果、复用证据、owner、风险/权限、检查/E2E、文档和未验收项。已确认、推断、UNKNOWN、runtime-pending 分开；无证据不勾选 PASS。
4. 等最新 HEAD 四项 CI，通过且任务已授权合并则按第 6 节集成；若任务已明确覆盖部署及必要验收，连续执行，不重复询问。未包含部署授权的不跟随文档/代码合入自动执行。

### 文档检查与会话验证

[现有 checker](../scripts/check_engineering_docs.py) 检查活入口/PR 模板的本地文件链接、标题锚点和必读引用，不请求远端 URL、不导入业务、不验证全部历史档案或文字语义。新增活入口按需加入原检查清单，不扩大成复杂治理工具。

新会话从根 AGENTS 发现必读引用并检索代码；不支持自动加载的客户端需显式加载。验证应记录独立会话、目标 revision/文档快照、读取与检索证据、最小方案和权限判断；跨设备未完成如实列明，不冒充全客户端保证。实际验证记录见[现有报告](GOVERNANCE_VALIDATION_REPORT.md)。

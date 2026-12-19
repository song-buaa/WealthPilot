# WealthPilot 4.1 B0 生产迁移与回滚 Runbook

状态：开发候选的离线操作说明。**本轮未获生产迁移、启停、部署或真实交易授权；以下步骤均未在生产执行。** 通用发布权限与质量门以 [治理规范](PROJECT_GOVERNANCE.md) 为准；实现与 Schema 清单见 [B0 实现说明](B0_IMPLEMENTATION.md)。

## 1. 发布前独立验收条件

- 固定正式合并的完整 Git SHA，并按[发布流程](PROJECT_GOVERNANCE.md#github-集成与-mac-mini-部署)核对受验 Git Tree；在 ARM 候选环境验证 `ib_async==2.1.0` / `tigeropen==3.5.8`。不原地升级已运行的生产环境。
- 私下盘点 Web/Core/MCP 的实际组件 SHA、启动入口、数据库和契约路径、UID、0600 文件/0700 目录、inode、WAL、Portfolio 和物理索引。当前生产实际状态 UNKNOWN，不用开发机结果替代。
- 确认一个完整券商账户只有一个 canonical Portfolio。订单 broker=ibkr 对应持仓 broker=snowball、source_channel=ibkr、实际同一账户。两套配置、多 Portfolio 归属、旧 run.owner=NULL 或证券身份碰撞均先人工核实，不能按最近一次 run、U 前缀或 Portfolio 1 猜测。
- 私下列出历史 UNKNOWN/SUBMITTED、缺 ref/owner、已确认但无订单关联的旧策略/Batch。新代码拒绝这些不明授权重放。历史 NULL 字段不批量生成 submission_key；缺失真实 ref 的历史请求无法自动恢复，必须券商核实后重新发起独立人工意图。
- 在单独授权的只读验收中验证 Gateway 的非零 clientId、账户过滤、Open/Completed/Executions 可见性、保留窗口、权限和重连。clientId=0 连接可能绑定手工单，B0 拒绝自动连接；不自动改 Master/clientId/Gateway Read-Only。
- 对克隆库先执行本节以下全部流程，包括 DDL 中断恢复、身份订正和 prewrite restore。禁止把 CI 或 Mock 成交视为真实订单验收。

## 2. Schema 与历史数据策略

新增 5 个 nullable 列、1 个新唯一索引、0 张表：

| 表 | 字段 / 索引 | 必要性 |
|---|---|---|
| order_records | portfolio_id INTEGER | 固定认领时的 Portfolio，无 DEFAULT 1 |
| order_records | broker_account_id VARCHAR(100) | 固定实际执行账户，不能用 MCP opaque account_ref |
| order_records | submission_key VARCHAR(64) | 稳定幂等认领键；Batch 键不含确认版本 |
| order_records | submission_payload_json TEXT | 不可变的授权、epoch、量价/TIF、合约、风险与发送期限 |
| position_snapshot_runs | portfolio_id INTEGER | 从 reservation 到成功/失败/质量查询均绑定 Portfolio |
| order_records | uq_order_records_submission_key（非 NULL partial UNIQUE） | 跨进程/重启拒绝同一认领生成第二条记录 |

原 `uq_order_records_batch_submission(batch_id,confirmation_version,batch_leg_id) WHERE batch_id IS NOT NULL` 早已在数据库初始化代码中定义。本次在 ORM 同义声明并校验物理定义；生产缺失时才由显式迁移补齐。错误同名索引、重复键、部分 B0 Schema 或不明变更均阻断，不能用 IF NOT EXISTS 掩盖。

Schema 定义在 [app/b0_schema.py](../app/b0_schema.py)，工具在 [migrate_b0_safety.py](../scripts/migrate_b0_safety.py)。Shared 模式启动只验证，不自动 create_all/ALTER/创建默认 Portfolio，不放松 `app/shared_sqlite.py` 的精确 sqlite_master digest。

历史 PositionSnapshot、AuditLog、已发订单保持原样。仅对当前 Position 进行显式列举的 LSE 订正：实际 Portfolio/broker/account/source + stored conId/currency/ISIN 证据 + 整行指纹 CAS；只改 symbol/ticker，保留 ID、数量、成本及用户字段。CBU3 的 primaryExchange=EBS 仍按已验证 conId 对应 LSE/USD 上市身份。碰撞、不明 owner 或无证据行阻断，不能合并数量/删除一边。同步遇到这种待订正旧行也失败，不能先新建再 stale-delete 旧行。

订正计划拒绝重复 source ID，并检查计划内多个源是否映射同一 owner/canonical identity；不仅查询原表已有目标。克隆应用后及真实迁移事务内独立检查所有受影响目标的唯一性，冲突则回滚/停止，不生成 VERIFIED。Schema digest/inventory 一致不能替代这个业务不变量；无需增加索引或表。

## 3. 获得生产发布授权后执行

以下变量由操作员显式指定，所有路径位于生产代码外的私有目录；不要把其实际值或财务 payload 写入 PR。

1. 固定候选版本，完成组件/SDK/契约预检。在克隆库完成演练，记录计划、backup manifest 和 receipt。
2. 停止**全部**写入方（完整后端 lifespan 的 scheduler、poller、触发器、Web、restricted writer 及人工脚本）；协调 MCP 读连接。确认没有并发写入。`--writers-stopped` 是操作员断言，工具不负责停服务，也不自动更改配置。
3. 保持原文件 inode，使用 SQLite Backup API（工具复用现有 `snapshot.backup`）生成一致性备份和不可变 manifest。不能复制活动 WAL 文件冒充备份。
4. 创建私有迁移计划，核对旧/目标 digest、DDL 和数据 inventory；身份订正请求文件必须 0600，每项只含 `position_id`、`expected_fingerprint`。指纹通过工具 `row_fingerprint` 的整行规范 JSON 生成，先人工核对证据，不手改目标字段绕过检查。

```bash
PYTHON_DOTENV_DISABLED=1 "$PYTHON" scripts/migrate_b0_safety.py plan \
  --database "$DATABASE" --contract "$CONTRACT" --plan "$PLAN"
# 需要有证据的身份订正时，在 plan 命令增加 --corrections "$CORRECTIONS"。
PYTHON_DOTENV_DISABLED=1 "$PYTHON" scripts/migrate_b0_safety.py apply \
  --database "$DATABASE" --contract "$CONTRACT" --plan "$PLAN" \
  --backup "$BEFORE_BACKUP" --receipt "$RECEIPT" --writers-stopped
PYTHON_DOTENV_DISABLED=1 "$PYTHON" scripts/migrate_b0_safety.py verify \
  --database "$DATABASE" --contract "$CONTRACT"
```

工具在内存克隆上演练相同 DDL/CAS，apply 前重验原契约、整库 inventory 和计划，BEGIN IMMEDIATE 内执行并校验目标 inventory、索引和 integrity_check。完成后原地保存数据库，原子 0600 + fsync 更新**本实例已演练的精确 digest**和 receipt 引用；原契约中的历史迁移 reference 不重写。已迁移的库重新 plan 得到空 DDL；重复 apply 同 receipt 拒绝，不覆盖证据。

5. 若 DDL 已提交但契约未更新：保持所有服务停止。仅在 receipt 的目标 digest/inventory、原文件身份和完整契约均匹配，且从未重新启用 writer 时，显式执行：

```bash
PYTHON_DOTENV_DISABLED=1 "$PYTHON" scripts/migrate_b0_safety.py resume-contract \
  --database "$DATABASE" --contract "$CONTRACT" --receipt "$RECEIPT" --writers-stopped
```

不明部分状态不自动补 DDL、不签任意新 hash；停止并人工审查。**恢复契约不等于可以启动旧完整后端。**

6. 在任何 writer 启动前先标记不可退回数据的边界：

```bash
PYTHON_DOTENV_DISABLED=1 "$PYTHON" scripts/migrate_b0_safety.py mark-writers-enabled \
  --database "$DATABASE" --contract "$CONTRACT" --receipt "$RECEIPT"
```

此步骤先于启动，哪怕之后启动失败也保守视为写入可能发生。只启动匹配 Schema 的固定候选；依次验证严格契约、只读数据、来源/账户/Portfolio、一笔请求恢复及 Web 人工授权护栏。真实下单、撤单、同步和持仓写入仍需分别授权。本轮不执行这些步骤。

## 4. 回滚与停止条件

- **writer 从未重新启用且 target inventory 完全未变**：经单独恢复授权，可执行 `restore-prewrite`。工具验证原 backup manifest，先 Backup API 保存当前迁移态，再通过 SQLite Backup API 原地恢复，保持 inode/0600、重设 WAL、校验原 schema/inventory 并恢复原契约。

```bash
PYTHON_DOTENV_DISABLED=1 "$PYTHON" scripts/migrate_b0_safety.py restore-prewrite \
  --database "$DATABASE" --contract "$CONTRACT" --receipt "$RECEIPT" \
  --backup "$PRESERVED_MIGRATED_BACKUP" --writers-stopped
```

- **writer 曾重新启用、存在任何新写入，或事实不明**：禁止旧库覆盖、反向 DROP COLUMN、盲目恢复契约。保留订单认领、成交和审计，停止 mutation，优先 forward fix 或核实兼容的只读降级。数据库回滚不能撤销券商已接单。
- 不把旧完整后端作为安全代码回滚：旧孤儿扫描可能误撤销，旧同步可能跨 Portfolio 删除；关闭实盘开关不能阻止这些本地写入。
- 原 `snapshot.restore` 会替换 inode 并设 0400，不能直接当共享 WAL 的 B0 回滚；不得绕开路径/属主/inode/digest 校验。
- 任一账户多义、索引/Schema 不符、契约变化、备份不一致、UNKNOWN/NOT_FOUND、超出券商历史窗口、SDK/权限未核实或证据冲突：停止相应写入/交易，保留 UNKNOWN/ATTENTION_REQUIRED，人工核实。不得自动补单。


## 5. macOS 共享库跨重启身份合同

在使用新校验代码的授权维护窗口内，用 [shared_database.py](../pocs/poc03_mac_mini/shared_database.py) 的 `--upgrade-identity` 先做只读计划。停止共享库的全部旧消费者并完成一致性备份后，再加 `--apply --services-stopped`。该入口先验证 v1 当前绑定和数据库完整性，保存原合同，再原子写入 v2 合同。它不执行 DDL、数据回写、服务切换或系统重启。旧代码不能读取 v2，必须先确认启动入口全部指向兼容代码。

v2 使用 macOS 卷 UUID、inode 和文件创建时间保持同一文件跨重启的身份，继续绑定路径、属主、权限、WAL、Schema 和 Portfolio。非 macOS 保留 v1 的原设备号与 inode 校验。卷 UUID 或创建时间无法取得时拒绝启动。

若曾用单次设备编号修正恢复 v1 服务，升级时用 `--identity-predecessor` 指定当时保存的原私有合同，以保留正式 Policy 和快速发布收据的原始身份。该文件必须与现役 v1 合同除设备编号外一致。合法备份恢复仍走原 `--restore-manifest` 及停写门禁，以恢复后的实际文件生成新物理身份，保留历史 Policy 证明。数据库被替换或迁移来源无法证明时即停止。

依次验收 Backend、私有 Web、MCP、本机 Worker 和真实 ChatGPT MCP，另核对 ACTIVE 政策及原日程。已记录的定时任务无需为恢复而重跑。整机重启验证单独授权，分别记录数据卷解锁和服务恢复。

## 4.7 B-1 每日资产状态迁移

沿本指南原计划、备份、隔离恢复、应用、绑定、验收及恢复路径，显式选 `--stage daily_state`。PM7 串行协调最终候选、执行人和写入停止窗口。仅新增 `portfolio_daily_asset_states`，禁止数据纠正参数。复用相同 SQLite 文件及 Portfolio 绑定，核对实际启动配置、WAL、摘要、备份 manifest 和隔离恢复，所有写者停止后再生成最终 plan。迁移前后的其他表库存应一致，摘要只出现新增表。以原 `verify` 及 `mark-writers-enabled` 完成留证再重启写者。

部署后复核受保护版本、原 Web/Backend/MCP 读取、旧 U1 和财富趋势。使用 `scripts/manage_daily_asset_state.py seed-opening --database … --contract …` 从原 #100 追加批准的 PARTIAL 期初并核对原始哈希和捕获时间。该命令幂等。通过生产门禁后，用相同脚本的 `enable` 更新私有启用文件，`status --day YYYY-MM-DD` 只回传摘要及六来源覆盖。既有 APScheduler 在 00:10 BJT 触发，业务边界始终为 00:00 BJT。后补留存依赖已有效的原始事实或已存 U1，缺日仍披露，不提取后到的最新数值填历史。区分调度注册、自然执行、历史读回及源质量。

如需暂停写入，按原运营权限撤下私有 `daily-asset-state-enabled.json`，保留新增表及全部修订。标记重新开放写入后，或 B-1 已经持久化新事实时，只允许前向修复或保持新表的代码回退，禁止用旧备份覆盖当前数据库。断点处保留原迁移收据并遵循原 `resume-contract` 范围。

## 手工财富操作回执显式迁移

`--stage manual_wealth` 沿用本指南的停写、计划、备份、隔离恢复、应用、绑定和复启顺序。计划只应包含一条 `CREATE TABLE manual_wealth_receipts`，所有旧表的行数和摘要应一致，新表初始为空。以 `(portfolio_id, preview_id)` 作为复合主键。准入核对须覆盖共享库物理身份、Portfolio、旧归档收据和 ACTIVE Policy 读回。

在准确同树制品通过发布门禁且串行窗口获授权后，停写并重新生成计划。校验备份和独立恢复，执行 `apply` 及 `verify`，记录 `mark-writers-enabled` 后才启动写者。仍处于停写且没有新事实时按原规程核准恢复。开放写入后只考虑保留回执的兼容代码回退或前向修复。

V2 安装验收后，已签收的增表或增索引发布可用 `wealthpilot-mini-deploy migrate <完整合并SHA>`。先 stage，再完成候选、前序和 profile 核对。复用原 SQLite Backup API、旧库存核对、正式绑定和停写标记。遇到 `SHARED_RELEASE_PENDING_OPERATOR_RECOVERY` 先查受保护待办和服务用户迁移收据，依本指南原断点恢复条款处理。DDL 开始后若失败，保留停写和现库，禁止自动覆盖旧备份。

### Mini 发布认证与限流续办

V2.1 在原受限 SSH 和 sudo 入口中统一读取 GitHub 发布证据。使用仅授权 WealthPilot 仓库的 fine-grained PAT，权限为 Metadata、Contents、Pull requests、Actions 只读。Git 仓库下载及依赖安装沿原公开通道。仓库候选、服务用户、构建进程均不接收 GitHub 凭据。凭据仅存于 Mini 受保护部署目录的 root 专用文件，权限 `0600`。任何失效或权限错误均停止，凭据不得降级为匿名请求。

初装与轮换使用从准确 PR Tree 制成的本机受保护安装材料。GitHub 账户所有者在官方授权页设置有效期和仅该仓库的只读权限。向本机隐藏输入提示配置专用 token，切勿经过聊天、命令参数、日志或 Git。轮换后运行原 `wealthpilot-mini-deploy probe` 验证并撤销旧凭据。一次性管理员安装不改服务运行版本或 sudo 规则。

stage 将本机 Git 对象的准确 Tree 与受保护的 GitHub 证据比对。probe 和 apply 直接复用实时 GitHub ancestry 响应中与完整 Commit SHA 绑定的 Tree。PR 关联、最新 workflow run 与 attempt 一律实时读取。仅允许对精确 run/attempt 的 jobs 响应发送条件请求，GitHub 实时返回 304 后才可消费已验完整性的本机副本。缓存过期、候选或 attempt 变化，以及摘要不符均按新响应验证。

Primary 额度归零按 reset 恢复，secondary 按 Retry-After 或至少一分钟退避，网络和上游错误有限重试。所有等待在生产锁及停写之前完成，恢复时重新核对前序、最新 main 归属及准确 CI。迁移同时重查维护窗口及原 profile。生产前序改变或迁移窗口关闭时停止本次执行。GitHub 账号的额度通常为 5,000 次每小时，以 `probe` 的实际读回为准。正常部署通过下一次真实有业务需求的生产发布补证。

国金原 GUI LaunchAgent 退役后，发布预检接受两种状态。已加载时必须空闲；未加载时必须同时取得同一用户域、同一标签的明确 `disabled` 覆盖。运行中、缺少禁用证据、读取状态失败或仍有国金同步进程都阻断。部署器修复沿原管理员维护入口，只替换受保护预检代码，保留旧版本备份，现有 SSH、sudo、GitHub 凭据及其他发布门禁沿用。
